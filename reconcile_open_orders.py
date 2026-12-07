"""CLI entrypoint for reconciling work orders stuck in non-terminal states."""

import sys

from phx_sync.config import get_settings
from phx_sync.sync.work_orders import reconcile_open_orders

if __name__ == "__main__":
    cfg = get_settings()
    args = sys.argv[1:]
    if "--startup" in args:
        reconcile_open_orders(start_date=cfg.reconcile_startup_start_date, settings=cfg)
    elif args:
        arg = args[0].strip()
        if arg.isdigit():
            reconcile_open_orders(lookback_days=int(arg), settings=cfg)
        else:
            reconcile_open_orders(start_date=arg, settings=cfg)
    else:
        reconcile_open_orders(lookback_days=cfg.reconcile_lookback_days, settings=cfg)
