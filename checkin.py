"""원신 HoYoLAB 출석 + 리딤 코드 자동 입력. GitHub Actions에서 하루 한 번 실행."""

import asyncio
import html
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import genshin
from genshin.client.manager.cookie import fetch_cookie_with_stoken_v2

CODES_API = "https://hoyo-codes.seria.moe/codes?game=genshin"
CODES_API_2 = "https://api.ennead.cc/mihoyo/genshin/codes"  # 보조: hoyo-codes가 놓치는 코드가 있음
REDEEM_INTERVAL = 6  # 코드 입력 사이 쿨다운(초)
KST = timezone(timedelta(hours=9))
# 한 번 성공했거나 "이미 사용"으로 나온 코드 기록. 여기 있는 코드는 다시 입력하지 않는다
# (이미 받은 코드를 또 넣으면 서버가 성공을 주고 게임엔 빈 우편만 오는 경우가 있음).
# Actions가 실행 후 이 파일을 커밋해서 다음 실행에 이어진다.
HISTORY_FILE = Path(__file__).with_name("redeemed.json")


def load_history() -> dict[str, dict]:
    if not HISTORY_FILE.exists():
        return {}
    return {k.upper(): v for k, v in json.loads(HISTORY_FILE.read_text(encoding="utf-8")).items()}


def save_history(history: dict[str, dict]) -> None:
    HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def env(name: str) -> str:
    return os.environ.get(name, "").strip()


TELEGRAM_RETRY_DELAYS = (3, 10)  # 2·3번째 시도 전 대기(초). 순간적인 연결 끊김 대비 (ssal과 같은 방식)


async def telegram_send(session: aiohttp.ClientSession, url: str, payload: dict) -> tuple[int, str]:
    """전송 1건 → (HTTP 상태, 응답). 네트워크 오류·5xx·429는 최대 3번까지 다시 보낸다.
    400 같은 4xx는 다시 보내도 같으므로 바로 돌려준다 (HTML 거부 시 일반 텍스트 재전송용)."""
    status, body = 0, ""
    for attempt in range(len(TELEGRAM_RETRY_DELAYS) + 1):
        wait = TELEGRAM_RETRY_DELAYS[attempt] if attempt < len(TELEGRAM_RETRY_DELAYS) else 0
        try:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=20)) as r:
                status, body = r.status, await r.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            status, body = 0, repr(e)
        if status == 200 or (400 <= status < 500 and status != 429):
            return status, body
        print(f"Telegram 전송 실패({status or '연결 오류'}, {attempt + 1}번째): {body[:200]}")
        if status == 429:
            try:
                wait = min(float(json.loads(body)["parameters"]["retry_after"]), 30)
            except (ValueError, KeyError, TypeError):
                pass
        if attempt < len(TELEGRAM_RETRY_DELAYS):
            await asyncio.sleep(wait)
    return status, body


async def notify(text: str) -> None:
    token, chat_id = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("(Telegram 미설정, 알림 생략)")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    async with aiohttp.ClientSession() as session:
        status, body = await telegram_send(session, url, {"chat_id": chat_id, "text": text, "parse_mode": "HTML"})
        if status == 200:
            return
        if status == 400:  # HTML 서식을 거부함 → 서식 없이 다시
            print(f"Telegram HTML 거부: {body[:200]} → 일반 텍스트로 재전송")
            plain = html.unescape(re.sub(r"</?(b|i|code)>", "", text))
            status, body = await telegram_send(session, url, {"chat_id": chat_id, "text": plain})
        if status != 200:
            print(f"Telegram 알림 최종 실패({status}): {body[:200]}")


async def build_cookies() -> tuple[dict[str, str], str]:
    """stoken이 있으면 매번 ltoken/cookie_token을 새로 발급받고, 없으면 붙여넣은 쿠키를 그대로 쓴다."""
    ltuid, ltmid = env("LTUID_V2"), env("LTMID_V2")
    if env("STOKEN"):
        fresh = await fetch_cookie_with_stoken_v2(
            {"stoken": env("STOKEN"), "ltmid_v2": ltmid, "ltuid_v2": ltuid}, token_types=[2, 4]
        )
        cookies = {
            "ltoken_v2": fresh["ltoken_v2"],
            "cookie_token_v2": fresh["cookie_token_v2"],
            "ltuid_v2": ltuid,
            "ltmid_v2": ltmid,
            "account_id_v2": ltuid,
            "account_mid_v2": ltmid,
        }
        return cookies, "stoken"

    cookies = {"ltoken_v2": env("LTOKEN_V2"), "ltuid_v2": ltuid}
    if ltmid:
        cookies["ltmid_v2"] = ltmid
        cookies["account_mid_v2"] = ltmid
    if env("COOKIE_TOKEN_V2"):
        cookies["cookie_token_v2"] = env("COOKIE_TOKEN_V2")
        cookies["account_id_v2"] = ltuid
    return cookies, "pasted"


async def get_json(session: aiohttp.ClientSession, url: str) -> dict:
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
        r.raise_for_status()
        return await r.json(content_type=None)


def ennead_rewards(rewards: list[str]) -> str:
    """['Primogem ×60', 'Mora ×10,000'] -> 'Primogem*60;Mora*10000' (hoyo-codes 형식으로 맞춤)"""
    out = []
    for r in rewards:
        name, sep, n = r.rpartition("×")
        out.append(f"{name.strip()}*{n.replace(',', '').strip()}" if sep else r)
    return ";".join(out)


async def fetch_codes() -> list[dict]:
    """두 코드 사이트를 합친다 (한쪽에만 올라오는 코드가 있음). 한쪽이 죽어도 다른 쪽으로 진행."""
    codes: dict[str, dict] = {}
    failures = []
    async with aiohttp.ClientSession() as session:
        try:
            data = await get_json(session, CODES_API)
            for c in data.get("codes", []):
                if c.get("status") == "OK":
                    codes.setdefault(c["code"].upper(), c)
        except Exception as e:
            failures.append(f"hoyo-codes: {type(e).__name__}: {e}")
        try:
            data = await get_json(session, CODES_API_2)
            for c in data.get("active", []):
                codes.setdefault(c["code"].upper(), {"code": c["code"], "rewards": ennead_rewards(c.get("rewards", []))})
        except Exception as e:
            failures.append(f"ennead: {type(e).__name__}: {e}")
    for f in failures:
        print(f"[codes] 코드 목록 실패 — {f}")
    if len(failures) == 2:
        raise RuntimeError("코드 사이트 2곳 모두 실패: " + " / ".join(failures))
    return list(codes.values())


def kst_now() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M")


# 보상 이름 → (아이콘, 한글 이름). 목록에 없으면 키워드로 아이콘만 고르고 영문 이름 그대로 쓴다.
REWARD_NAMES = {
    "primogem": ("💎", "원석"),
    "mora": ("🪙", "모라"),
    "hero's wit": ("📘", "영웅의 경험"),
    "adventurer's experience": ("📗", "모험가의 경험"),
    "wanderer's advice": ("📙", "방랑자의 경험"),
    "mystic enhancement ore": ("⛏️", "정제용 마법 광물"),
    "fine enhancement ore": ("⛏️", "정제용 우수 광물"),
    "enhancement ore": ("⛏️", "정제용 광물"),
}
REWARD_ICONS = [  # (키워드, 아이콘) — 위 표에 없는 보상용 (출석 보상은 한글 이름으로 옴)
    (("원석",), "💎"),
    (("모라",), "🪙"),
    (("경험",), "📘"),
    (("광물",), "⛏️"),
    (("teachings", "guide", "philosophies", "가르침", "인도", "철학"), "📜"),
    (("noodles", "chicken", "meal", "dish", "soup"), "🍲"),
    (("geode", "replication"), "🧊"),
]


def format_reward(name: str, amount: str) -> str:
    key = name.strip().lower()
    icon, label = REWARD_NAMES.get(key, (None, name.strip()))
    if icon is None:
        icon = next((i for words, i in REWARD_ICONS if any(w in key for w in words)), "❔")  # 처음 보는 아이템
    num = f"{int(amount):,}" if amount.isdigit() else amount
    # 모라는 개수가 아니라 금액이라 × 없이 (출석 보상은 한글 '모라'로 옴)
    return f"{icon} {html.escape(label)} {num}" if icon == "🪙" else f"{icon} {html.escape(label)} ×{num}"


def format_rewards(rewards: str) -> str:
    """'Primogem*30;Mora*20000' -> '💎 원석 ×30\n🪙 모라 20,000' (한 줄에 보상 하나)"""
    parts = [r.split("*", 1) for r in rewards.split(";") if r.strip()]
    if not parts:
        return "보상 정보 없음"
    if any(len(p) != 2 for p in parts):  # 형식이 다른 자유 텍스트는 그대로
        return html.escape(rewards)
    return "\n".join(format_reward(n, a.strip()) for n, a in parts)


async def redeem_all(client: genshin.Client, uid: int) -> dict:
    result = {"total": 0, "new": [], "claimed": 0, "skipped": 0, "errors": []}
    codes = await fetch_codes()
    result["total"] = len(codes)
    history = load_history()
    for c in codes:
        code = c["code"]
        if code.upper() in history:  # 이미 처리한 코드는 서버에 보내지 않음
            result["claimed"] += 1
            print(f"[redeem] {code}: 기록상 이미 사용 ({history[code.upper()]['status']}), 건너뜀")
            continue
        for attempt in range(3):
            try:
                await client.redeem_code(code, uid)
                rewards = format_rewards(c.get("rewards", "")).replace("\n", "\n    ")
                result["new"].append(f"🔑 <code>{html.escape(code)}</code>  <i>{kst_now()[11:]}</i>\n    {rewards}")
                history[code.upper()] = {"status": "redeemed", "at": utc_now()}
                save_history(history)  # 중간에 실패해도 기록은 남도록 바로 저장
                print(f"[redeem] {code}: 성공")
            except genshin.errors.RedemptionCooldown:
                print(f"[redeem] {code}: 쿨다운, 재시도 {attempt + 1}/3")
                await asyncio.sleep(REDEEM_INTERVAL * 2)
                continue
            except genshin.errors.RedemptionClaimed:
                result["claimed"] += 1
                history[code.upper()] = {"status": "claimed", "at": utc_now()}
                save_history(history)  # 중간에 실패해도 기록은 남도록 바로 저장
                print(f"[redeem] {code}: 이미 사용")
            except (genshin.errors.RedemptionInvalid, genshin.errors.RedemptionRegionLock) as e:
                result["skipped"] += 1
                print(f"[redeem] {code}: {type(e).__name__}")
            except genshin.InvalidCookies:
                raise
            except genshin.GenshinException as e:
                print(f"[redeem] {code}: {e}")
                result["errors"].append(f"{code}: {e.msg or e}")
            break
        else:
            result["errors"].append(f"{code}: 쿨다운으로 3회 실패")
        await asyncio.sleep(REDEEM_INTERVAL)
    return result


async def main() -> int:
    lines: list[str] = []
    failed = False

    try:
        cookies, source = await build_cookies()
    except genshin.GenshinException as e:
        await notify(f"❌ <b>원신</b> stoken 만료/무효: {html.escape(str(e))}\n→ 로컬에서 <code>uv run manage.py login</code> 다시 실행")
        print(f"stoken refresh 실패: {e}")
        return 1

    client = genshin.Client(cookies, game=genshin.Game.GENSHIN, region=genshin.Region.OVERSEAS, lang="ko-kr")

    # 1) 출석
    try:
        reward = await client.claim_daily_reward()
        lines.append(f"✅ 출석 완료 — {format_reward(reward.name, str(reward.amount))}")
    except genshin.AlreadyClaimed:
        lines.append("✅ 출석 — 오늘 이미 완료")
    except genshin.InvalidCookies:
        failed = True
        hint = "uv run manage.py login" if source == "stoken" else "uv run manage.py login (또는 paste)"
        lines.append(f"❌ 출석 실패: 쿠키 만료/무효 → <code>{hint}</code>")
    except genshin.GenshinException as e:
        failed = True
        lines.append(f"❌ 출석 실패: {html.escape(str(e))}")

    # 2) 리딤 코드
    if "cookie_token_v2" not in cookies:
        lines.append("⚠️ 리딤 생략: cookie_token_v2/stoken 없음 → <code>uv run manage.py login</code>")
    elif not failed:
        try:
            accounts = [a for a in await client.get_game_accounts() if a.game == genshin.Game.GENSHIN]
            uid = int(env("GENSHIN_UID") or max(accounts, key=lambda a: a.level).uid)
            r = await redeem_all(client, uid)
            summary = f"🎁 코드 {r['total']}개 — 새로 <b>{len(r['new'])}</b> · 이미 사용 {r['claimed']}"
            if r["skipped"]:
                summary += f" · 무효/지역제한 {r['skipped']}"
            lines.append(summary)
            if r["new"]:
                lines.append("")
                lines.append("\n\n".join(r["new"]))
            if r["errors"]:
                lines.append("\n⚠️ 코드 오류")
                lines.extend(f"  • {html.escape(e)}" for e in r["errors"])
        except genshin.InvalidCookies:
            failed = True
            lines.append("❌ 리딤 실패: cookie_token 만료/무효 → <code>uv run manage.py login</code>")
        except Exception as e:  # 코드 API 장애 등은 출석 결과와 분리해서 알림
            failed = True
            lines.append(f"❌ 리딤 실패: {type(e).__name__}: {html.escape(str(e))}")

    message = f"🌙 <b>원신 자동</b> · {kst_now()[5:].replace('-', '/')}\n\n" + "\n".join(lines)
    print(message)
    await notify(message)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
