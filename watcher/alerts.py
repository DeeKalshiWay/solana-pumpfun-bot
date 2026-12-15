"""Alert text and delivery. Uses the bot's Telegram helper, and always prints too."""

from __future__ import annotations

from typing import Any

from watcher.log import logger


def send(text: str) -> None:
    logger.info("[watcher alert] " + text.replace("\n", " | "))
    try:
        from logger.telegram_alerts import send_alert

        send_alert(text)
    except Exception as e:  # never let alerting break the watcher
        logger.debug(f"[watcher] telegram send skipped: {e}")


def short(addr: str) -> str:
    return f"{addr[:4]}…{addr[-4:]}" if len(addr) > 10 else addr


def cluster_text(mint: str, wallets: list[str], scores: dict[str, dict[str, Any]],
                 rug: dict[str, Any], risk: dict[str, Any] | None = None) -> str:
    lines = [f"👀 {len(wallets)} proven wallets bought {short(mint)} (PAPER, no trade placed)"]
    for w in wallets:
        s = scores.get(w, {})
        lines.append(f"• {short(w)}: {s.get('win_rate', 0):.0%} wins, "
                     f"{s.get('pnl_sol', 0):+.1f} SOL over {s.get('closed', 0)}")
    if risk:
        icon = {"high": "🚨", "caution": "⚠️"}.get(risk.get("band", ""), "✅")
        why = "; ".join(risk.get("reasons") or []) or "no rug signs"
        lines.append(f"{icon} Rug risk {risk.get('score', 0)}/100 "
                     f"{str(risk.get('band', '')).upper()}: {why}")
    else:
        flags = rug.get("flags") or []
        lines.append("⚠️ " + "; ".join(flags) if flags else "✅ no rug flags")
    lines.append(f"https://pump.fun/coin/{mint}")
    return "\n".join(lines)


def rugger_launch_text(mint: str, creator: str, name: str) -> str:
    return (f"🚫 Known rugger {short(creator)} just launched {name or short(mint)}. Avoid.\n"
            f"https://pump.fun/coin/{mint}")
