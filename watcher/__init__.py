"""Wallet watcher: a $0/month, paper-only wallet intelligence layer.

It never signs or sends a transaction. It reads public chain data over a free
RPC tier, scores wallets on their pump.fun history, alerts on Telegram when
several proven wallets buy the same token, flags rug signs, and logs what each
alert would have made on paper.

Run it with ``python -m watcher run``. See ``watcher/README.md``.
"""
