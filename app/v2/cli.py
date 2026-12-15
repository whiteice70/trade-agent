"""v2 operational CLI: dispatcher / worker loops, mailbox sync, reindex, data migration."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from ..config import Settings
from ..context import AppContext
from ..db import tenant_scope
from ..utils import new_id


def cmd_dispatcher_loop(args) -> int:
    ctx = AppContext(Settings.from_env())
    print(json.dumps({"ok": True, "service": "dispatcher", "interval": args.interval}), flush=True)
    try:
        while True:
            tick = __import__("app.worker.v2", fromlist=["dispatch_cycle"]).dispatch_cycle(
                ctx, args.dispatcher_id or new_id("disp"), publish=True, limit=args.batch)
            if args.once:
                print(json.dumps({"dispatched": len(tick["dispatched"]), "republished": len(tick["republished"]),
                                  "reclaimed": tick["reclaimed"]}))
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        ctx.close()


def cmd_worker_loop(args) -> int:
    from ..worker.v2 import list_ready, reclaim_expired, run_job_message

    ctx = AppContext(Settings.from_env())
    print(json.dumps({"ok": True, "service": "worker", "interval": args.interval}), flush=True)
    try:
        while True:
            processed = 0
            for j in list_ready(ctx, limit=args.batch):
                res = run_job_message(ctx, j["job_id"], worker_id=args.worker_id or f"inline:{new_id('w')[:8]}")
                if res.get("result") != "not_claimed":
                    processed += 1
            reclaim_expired(ctx)
            if args.once:
                print(json.dumps({"processed": processed}))
                return 0
            if processed == 0:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    finally:
        ctx.close()


def cmd_sync(args) -> int:
    from ..integrations.mail_sync import sync_channel
    from ..models import ChannelAccount
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    ctx = AppContext(Settings.from_env())
    try:
        engine = create_engine(ctx.settings.admin_database_url)
        Session = sessionmaker(bind=engine)
        with Session() as db:
            acct = db.query(ChannelAccount).filter(ChannelAccount.account_key == args.account).first()
            if acct is None:
                print(json.dumps({"ok": False, "error": f"channel account {args.account} not found"}))
                return 1
            tenant_id, channel_id = acct.tenant_id, acct.id
        res = sync_channel(ctx, tenant_id, channel_id, folder=args.folder, trace_id=new_id("tr_"))
        print(json.dumps({"ok": True, **res}, ensure_ascii=False, default=str))
        return 0
    finally:
        ctx.close()


def cmd_reindex(args) -> int:
    from ..integrations.retrieval import reindex_tenant
    from ..models import Tenant
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    ctx = AppContext(Settings.from_env())
    try:
        engine = create_engine(ctx.settings.admin_database_url)
        Session = sessionmaker(bind=engine)
        out = {}
        with Session() as db:
            tenants = db.query(Tenant).all()
            for t in tenants:
                with tenant_scope(t.id):
                    with ctx.db.tx(tenant_id=t.id) as s:
                        out[t.slug] = reindex_tenant(ctx, s, t.id)
        print(json.dumps({"ok": True, "tenants": out}, ensure_ascii=False))
        return 0
    finally:
        ctx.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.v2.cli")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("dispatcher-loop")
    p.add_argument("--interval", type=float, default=1.0)
    p.add_argument("--batch", type=int, default=20)
    p.add_argument("--dispatcher-id", dest="dispatcher_id", default=None)
    p.add_argument("--once", action="store_true")
    p.set_defaults(fn=cmd_dispatcher_loop)
    p = sp.add_parser("worker-loop")
    p.add_argument("--interval", type=float, default=0.5)
    p.add_argument("--batch", type=int, default=20)
    p.add_argument("--worker-id", dest="worker_id", default=None)
    p.add_argument("--once", action="store_true")
    p.set_defaults(fn=cmd_worker_loop)
    p = sp.add_parser("sync")
    p.add_argument("--account", required=True)
    p.add_argument("--folder", default=None, choices=["inbox", "sentitems"])
    p.set_defaults(fn=cmd_sync)
    p = sp.add_parser("reindex")
    p.set_defaults(fn=cmd_reindex)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
