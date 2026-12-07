import unittest
import zlib
from datetime import datetime
from unittest.mock import MagicMock, patch

from phx_sync.db import quote_ident, safe_name
from phx_sync.sync.work_orders import (
    _diff_and_upsert,
    _effective_row_for_fingerprint,
    build_date_chunks,
    compute_row_fingerprint,
    fetch_backfill_rows,
    fetch_rows_by_ids,
    fetch_source_rows,
    load_open_order_ids,
    map_sql_type,
    normalize_val_for_fp,
    upsert_rows_batch,
    validate_iso_date,
)


class TestWorkOrders(unittest.TestCase):
    def test_quote_ident_escapes_backticks(self):
        self.assertEqual(quote_ident("col`name"), "`col``name`")

    def test_safe_name_sanitizes(self):
        self.assertEqual(safe_name("VW_WinOrde-Traba!"), "VW_WinOrde_Traba")
        self.assertEqual(safe_name("!!!"), "column")

    def test_map_sql_type(self):
        self.assertEqual(map_sql_type("int"), "BIGINT")
        self.assertEqual(map_sql_type("nvarchar", -1), "LONGTEXT")
        self.assertEqual(map_sql_type("varchar", 120), "VARCHAR(120)")
        self.assertEqual(map_sql_type("datetime2"), "DATETIME")
        self.assertEqual(map_sql_type("decimal"), "DOUBLE")

    def test_normalize_val_for_fp(self):
        self.assertEqual(normalize_val_for_fp(None), "")
        self.assertEqual(normalize_val_for_fp(datetime(2026, 9, 11, 8, 30, 0)), "2026-09-11 08:30:00")
        self.assertEqual(normalize_val_for_fp("2026-09-11T08:30:00"), "2026-09-11 08:30:00")

    def test_fingerprint_matches_mysql_crc32_format(self):
        obs = "Instalación completada sin novedades"
        source_row = {"Estado": "Finalizada", "Observaciones OT": obs}
        mysql_row = {"Estado": "Finalizada", "Observaciones OT": zlib.crc32(obs.encode("utf-8"))}
        self.assertEqual(compute_row_fingerprint(source_row), compute_row_fingerprint(mysql_row))

    def test_fingerprint_changes_on_field_diff(self):
        row_a = {"Estado": "En camino", "Cuadrilla": "C1"}
        row_b = {"Estado": "Finalizada", "Cuadrilla": "C1"}
        self.assertNotEqual(compute_row_fingerprint(row_a), compute_row_fingerprint(row_b))

    def test_validate_iso_date_rejects_sql_injection(self):
        self.assertEqual(validate_iso_date("2026-09-11"), "2026-09-11")
        with self.assertRaises(ValueError):
            validate_iso_date("2026-09-11' OR '1'='1")

    def test_fetch_backfill_rows_uses_parameterized_query(self):
        mock_cursor = MagicMock()
        mock_cursor.description = [("OrdenId",), ("FechaCreacion",)]
        mock_cursor.fetchall.return_value = [(101, datetime(2026, 9, 12, 10, 0, 0))]
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        columns = [{"name": "OrdenId", "type": "int"}, {"name": "FechaCreacion", "type": "datetime"}]
        rows = fetch_backfill_rows(mock_conn, columns, start_date="2026-09-11")

        self.assertEqual(len(rows), 1)
        sql, params = mock_cursor.execute.call_args[0]
        self.assertIn("WHERE t.[FechaCreacion] >= ?", sql)
        self.assertEqual(params, ("2026-09-11",))

    def test_fetch_source_rows_uses_parameterized_lookback(self):
        mock_cursor = MagicMock()
        mock_cursor.description = [("OrdenId",)]
        mock_cursor.fetchall.return_value = [(1,)]
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        columns = [{"name": "OrdenId", "type": "int"}, {"name": "Fecha", "type": "datetime"}]
        fetch_source_rows(mock_conn, columns, lookback_days=2, tz_offset_hours=-5)

        sql, params = mock_cursor.execute.call_args[0]
        self.assertIn("DATEADD(day, -?, CAST(DATEADD(hour, ?, SYSUTCDATETIME()) AS date))", sql)
        self.assertEqual(params, (2, -5))

    def test_georeferencia_coalesce_does_not_trigger_false_positive_update(self):
        existing_raw = {"Estado": "Finalizada", "Georeferencia_tecnico": "-12.0464,-77.0428"}
        existing_fp = compute_row_fingerprint(existing_raw)

        source_row = {"OrdenId": 1001, "Estado": "Finalizada", "Georeferencia_tecnico": None}
        effective = _effective_row_for_fingerprint(source_row, existing_raw)
        self.assertEqual(compute_row_fingerprint(effective), existing_fp)

        with patch(
            "phx_sync.sync.work_orders.load_existing_rows",
            return_value={"1001": {"fingerprint": existing_fp, "raw": existing_raw}},
        ), patch("phx_sync.sync.work_orders.upsert_rows_batch") as mock_upsert:
            ins, upd, skip = _diff_and_upsert(
                MagicMock(),
                "vw_winordetraba",
                [{"name": "OrdenId"}, {"name": "Estado"}, {"name": "Georeferencia_tecnico"}],
                [source_row],
                ["OrdenId", "Estado", "Georeferencia_tecnico"],
            )
            self.assertEqual((ins, upd, skip), (0, 0, 1))
            mock_upsert.assert_not_called()

    def test_upsert_sorts_by_ordenid_and_retries_on_deadlock(self):
        class FakeDeadlockError(Exception):
            errno = 1213

        mock_cursor = MagicMock()
        mock_cursor.executemany.side_effect = [FakeDeadlockError("Deadlock"), None]
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        columns = [{"name": "OrdenId"}, {"name": "Estado"}]
        rows = [
            {"OrdenId": 300, "Estado": "Finalizada"},
            {"OrdenId": 100, "Estado": "Cancelada"},
            {"OrdenId": 200, "Estado": "Iniciada"},
        ]

        with patch("phx_sync.sync.work_orders.time.sleep"):
            upsert_rows_batch(mock_conn, "vw_winordetraba", columns, rows, ["OrdenId", "Estado"])

        self.assertEqual(mock_cursor.executemany.call_count, 2)
        _, sent_batch = mock_cursor.executemany.call_args[0]
        self.assertEqual([r[0] for r in sent_batch], [100, 200, 300])

    def test_load_open_order_ids_and_fetch_rows_by_ids(self):
        mock_my_cursor = MagicMock()
        mock_my_cursor.fetchall.return_value = [(101,), (205,)]
        mock_my_conn = MagicMock()
        mock_my_conn.cursor.return_value.__enter__.return_value = mock_my_cursor

        ids = load_open_order_ids(
            mock_my_conn,
            "vw_winordetraba",
            start_date="2026-11-25",
            before_date="2026-12-08",
            target_columns=["OrdenId", "Estado", "F.Visita", "FechaUltiEsta"],
        )
        self.assertEqual(ids, [101, 205])
        my_sql, my_params = mock_my_cursor.execute.call_args[0]
        self.assertIn("NOT IN (%s, %s, %s, %s)", my_sql)
        self.assertIn("COALESCE(`F.Visita`, `FechaUltiEsta`) >= %s", my_sql)
        self.assertEqual(my_params[-2:], ("2026-11-25", "2026-12-08"))

        mock_az_cursor = MagicMock()
        mock_az_cursor.description = [("OrdenId",), ("Estado",)]
        mock_az_cursor.fetchall.return_value = [(101, "Finalizada"), (205, "Cancelada")]
        mock_az_conn = MagicMock()
        mock_az_conn.cursor.return_value.__enter__.return_value = mock_az_cursor

        fetched = fetch_rows_by_ids(mock_az_conn, ids)
        self.assertEqual(len(fetched), 2)
        az_sql, az_params = mock_az_cursor.execute.call_args[0]
        self.assertIn("WHERE t.[OrdenId] IN (?, ?)", az_sql)
        self.assertEqual(az_params, (101, 205))

    def test_build_date_chunks_splits_long_range(self):
        chunks = build_date_chunks("2026-10-01", "2026-10-20", chunk_days=7)
        self.assertEqual(
            chunks,
            [
                ("2026-10-01", "2026-10-08"),
                ("2026-10-08", "2026-10-15"),
                ("2026-10-15", "2026-10-20"),
            ],
        )

    def test_fetch_backfill_rows_with_end_date_is_parameterized(self):
        mock_cursor = MagicMock()
        mock_cursor.description = [("OrdenId",)]
        mock_cursor.fetchall.return_value = [(101,)]
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cursor

        columns = [{"name": "OrdenId", "type": "int"}, {"name": "FechaCreacion", "type": "datetime"}]
        fetch_backfill_rows(mock_conn, columns, start_date="2026-10-01", end_date="2026-10-08")

        sql, params = mock_cursor.execute.call_args[0]
        self.assertIn("WHERE t.[FechaCreacion] >= ? AND t.[FechaCreacion] < ?", sql)
        self.assertEqual(params, ("2026-10-01", "2026-10-08"))


if __name__ == "__main__":
    unittest.main()
