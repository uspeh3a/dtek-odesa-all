import asyncio, io, json, os, datetime as dt
from zoneinfo import ZoneInfo
import requests
from PIL import Image, ImageDraw, ImageFont
from curl_cffi.requests import AsyncSession
from dtek_client import DtekClient
from dtek_client.browser_auth import get_cleared_cookies

# --- настройки ---
BOT_TOKEN = os.environ["BOT_TOKEN"]
# Один ID или несколько через запятую; для темы в группе: -100123:55
CHAT_IDS  = [c.strip() for c in os.environ["CHAT_ID"].split(",") if c.strip()]
# Адрес нужен сайту только для запроса, график приходит сразу по всем очередям
CITY      = os.environ.get("CITY", "м. Одеса")
STREET    = os.environ.get("STREET", "просп. Небесної Сотні")
BASE      = "https://www.dtek-oem.com.ua"
# Не публиковать «на завтра», пока ни у одной очереди нет отключений
# (обычно это значит, что график ещё не опубликован)
SKIP_EMPTY_TOMORROW = True
# ----------------

KYIV  = ZoneInfo("Europe/Kyiv")
HERE  = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "last_slots.json")

HALF = {
    "yes": ("on", "on"), "no": ("off", "off"),
    "first": ("off", "on"), "second": ("on", "off"),
    "maybe": ("maybe", "maybe"),
    "mfirst": ("maybe", "on"), "msecond": ("on", "maybe"),
}


async def fetch_fact():
    url = f"{BASE}/ua/shutdowns"
    cookies, csrf = await get_cleared_cookies(url)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "uk,en;q=0.9",
        "Origin": BASE, "Referer": url,
        "X-Requested-With": "XMLHttpRequest",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    }
    if csrf:
        headers["X-CSRF-Token"] = csrf
    session = AsyncSession(timeout=20.0, headers=headers, cookies=cookies,
                           impersonate="chrome120")
    async with DtekClient("oem", ajax_url=f"{BASE}/ua/ajax", session=session) as c:
        resp = await c.get_home_num(CITY, STREET)
        return resp.fact


def group_key(g):
    """GPV2.1 -> (2, 1)"""
    a, _, b = g.replace("GPV", "").partition(".")
    return int(a), int(b or 0)


def label(g):
    return g.replace("GPV", "")


def snapshot(slots):
    return {k: str(getattr(v, "value", v)).lower() for k, v in slots.items()}


def collect(fact):
    """(сегодня, {дата: {очередь: снимок слотов}}) для сегодня и завтра."""
    if fact.today_ts:
        today = dt.datetime.fromtimestamp(fact.today_ts, KYIV).date()
    else:
        today = dt.datetime.now(KYIV).date()
    days = {}
    for ts_str, groups in fact.days.items():
        d = dt.datetime.fromtimestamp(int(ts_str), KYIV).date()
        if not (today <= d <= today + dt.timedelta(days=1)):
            continue
        snaps = {g: snapshot(sl) for g, sl in groups.items()
                 if g.startswith("GPV") and sl}
        if snaps:
            days[d] = snaps
    return today, days


def has_outage(snaps):
    return any(v != "yes" for s in snaps.values() for v in s.values())


# ---------- состояние ----------

def load_state():
    if not os.path.exists(STATE):
        return {}
    with open(STATE, encoding="utf-8") as f:
        return json.load(f).get("days", {})


def save_state(state):
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump({"days": state}, f, ensure_ascii=False)


def plan(today, days, state):
    """[(дата, снимки, изменившиеся очереди, публиковалось_ли_раньше)]"""
    todo = []
    for d in sorted(days):
        snaps = days[d]
        key = d.isoformat()
        old = state.get(key)
        changed = [g for g in snaps if not old or old.get(g) != snaps[g]]
        if not changed:
            continue
        if SKIP_EMPTY_TOMORROW and d > today and old is None \
                and not has_outage(snaps):
            continue
        todo.append((d, snaps, changed, old is not None))
    return todo


# ---------- картинка ----------

TXT = {
    "title": "График отключений, Одесса",
    "upd": "Обновлено:",
    "queue": "Очередь",
    "legend": ["Свет есть", "Света нет", "Света не будет первые 30 мин.",
               "Света не будет вторые 30 мин.", "Возможно"],
}

FONT_DIRS = ["C:/Windows/Fonts/", "/usr/share/fonts/truetype/dejavu/",
             "/usr/share/fonts/truetype/liberation/"]
FONT_REG = ["arial.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"]
FONT_BOLD = ["arialbd.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"]


def font(size, bold=False):
    for d in FONT_DIRS:
        for name in (FONT_BOLD if bold else FONT_REG):
            try:
                return ImageFont.truetype(d + name, size)
            except OSError:
                pass
    return ImageFont.load_default()


def bolt(d, cx, cy, s, fill, outline=None):
    """Молния со сглаживанием: рисуется крупно и уменьшается."""
    k = 8
    pts = [(0.15, -1), (-0.65, 0.1), (-0.05, 0.1), (-0.2, 1), (0.65, -0.25), (0.05, -0.25)]
    size = int(2 * s + 8)
    left, top = round(cx - size / 2), round(cy - size / 2)
    px, py = (cx - left) * k, (cy - top) * k
    P = [(px + x * s * k, py + y * s * k) for x, y in pts]
    big = Image.new("RGBA", (size * k, size * k), (0, 0, 0, 0))
    bd = ImageDraw.Draw(big)
    bd.polygon(P, fill=fill)
    bd.line(P + [P[0]], fill=fill, width=int(k * 1.2), joint="curve")
    if outline:
        bd.line(P + [P[0]], fill=outline, width=k, joint="curve")
    small = big.resize((size, size), Image.LANCZOS)
    d._image.paste(small, (left, top), small)


def draw(snaps, day, day_name, updated, changed=None):
    ink, gray, line = "#1b2437", "#d3d4d6", "#c9cacc"
    groups = sorted(snaps, key=group_key)
    n = len(groups)
    used = set(v for sn in snaps.values() for k in sn
               for v in HALF.get(sn[k], ("on", "on")))

    x0, y0, lw, cw = 40, 195, 150, 36
    hh, rh = 80, 52
    xr, yb = x0 + lw + 24 * cw, y0 + hh + n * rh
    rows = 3 if "maybe" in used else 2
    W, H = 1090, yb + 23 + 30 * 1 + (44 if "maybe" in used else 0) + 40
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    d.text((40, 22), TXT["title"], font=font(34, True), fill=ink)

    tab = f"{day_name} {day:%d.%m.%y}"
    tf = font(24, True)
    tw = int(d.textlength(tab, font=tf))
    d.rounded_rectangle([40, 82, 40 + 70 + tw, 134], radius=14, fill="#ffe600")
    bolt(d, 68, 108, 11, ink)
    d.text((92, 93), tab, font=tf, fill=ink)
    upd = updated or f"{dt.datetime.now(KYIV):%d.%m.%Y %H:%M}"
    d.text((40, 160), f"{TXT['upd']} {upd}", font=font(17), fill="#5a6070")

    d.rectangle([x0, y0, xr, yb], outline=line, width=2, fill="white")

    for r, g in enumerate(groups):
        snap = snaps[g]
        ya = y0 + hh + r * rh
        yb2 = ya + rh - 1
        for i, k in enumerate(sorted(snap, key=int)):
            a_, b_ = HALF.get(snap[k], ("on", "on"))
            x = x0 + lw + i * cw
            mid = x + cw / 2
            for (xa, xb), st in (((x + 1, mid), a_), ((mid, x + cw - 1), b_)):
                if st == "off":
                    d.rectangle([xa, ya + 1, xb, yb2], fill=gray)
                elif st == "maybe":
                    d.rectangle([xa, ya + 1, xb, yb2], fill="#fff6bf")
            cx, cy = x + cw / 2, (ya + yb2) / 2
            if a_ == "off" and b_ == "off":
                bolt(d, cx, cy, 11, ink)
            elif a_ == "off" or b_ == "off":
                bolt(d, cx + (-8 if a_ == "off" else 8), cy, 10, "#ffe600", ink)
            elif a_ == "maybe" or b_ == "maybe":
                bolt(d, cx + (-8 if a_ == "maybe" else 8), cy, 10, "#ffffff", "#9a8f3a")

    for i in range(25):
        x = x0 + lw + i * cw
        d.line([x, y0, x, yb], fill=line, width=1)
    d.line([x0, y0 + hh, xr, y0 + hh], fill=line, width=1)
    for r in range(1, n):
        y = y0 + hh + r * rh
        d.line([x0, y, xr, y], fill=line, width=1)
    d.rectangle([x0, y0, xr, yb], outline=line, width=2)

    d.text((x0 + lw / 2, y0 + hh / 2), TXT["queue"], font=font(19, True),
           fill=ink, anchor="mm")
    for r, g in enumerate(groups):
        d.text((x0 + lw / 2, y0 + hh + r * rh + rh / 2), label(g),
               font=font(19, True), fill=ink, anchor="mm")

    f = font(17, True)
    for i in range(24):
        t = f"{i:02d}:00"
        bb = d.textbbox((0, 0), t, font=f)
        w, th = bb[2] + 6, bb[3] - bb[1]
        tmp = Image.new("RGBA", (w, th + 6), (255, 255, 255, 0))
        ImageDraw.Draw(tmp).text((3, 3 - bb[1]), t, font=f, fill=ink)
        tmp = tmp.rotate(90, expand=True)
        img.paste(tmp, (int(x0 + lw + i * cw + (cw - tmp.width) / 2),
                        y0 + (hh - tmp.height) // 2), tmp)

    legend = TXT["legend"]
    leg_rows = [[("on", legend[0]), ("off", legend[1]), ("first", legend[2]),
                 ("second", legend[3])]]
    if "maybe" in used:
        leg_rows.append([("maybe", legend[4])])
    for r, items in enumerate(leg_rows):
        y, x = yb + 23 + r * 44, 40
        for kind, text in items:
            d.rectangle([x, y, x + 34, y + 30], outline=line, fill="white")
            if kind == "off":
                d.rectangle([x + 1, y + 1, x + 34, y + 30], fill=gray)
                bolt(d, x + 17, y + 15, 8, ink)
            elif kind == "first":
                d.rectangle([x + 1, y + 1, x + 17, y + 30], fill=gray)
                bolt(d, x + 10, y + 15, 8, "#ffe600", ink)
            elif kind == "second":
                d.rectangle([x + 17, y + 1, x + 34, y + 30], fill=gray)
                bolt(d, x + 24, y + 15, 8, "#ffe600", ink)
            elif kind == "maybe":
                d.rectangle([x + 1, y + 1, x + 34, y + 30], fill="#fff6bf")
            d.text((x + 44, y + 4), text, font=font(15), fill=ink)
            x += 44 + int(d.textlength(text, font=font(15))) + 22

    buf = io.BytesIO()
    img.save(buf, "PNG")
    buf.seek(0)
    return buf


# ---------- отправка ----------

def day_name(d, today):
    return "на сегодня" if d == today else "на завтра"


def half_states(snap):
    out = []
    for k in sorted(snap, key=int):
        out += HALF.get(snap[k], ("on", "on"))
    return out


def runs(states, target):
    res, start = [], None
    for i, st in enumerate(states + [None]):
        if st == target and start is None:
            start = i
        elif st != target and start is not None:
            res.append((start, i))
            start = None
    f = lambda m: f"{m // 60:02d}:{m % 60:02d}"
    return [f"{f(s * 30)}–{f(e * 30)}" for s, e in res]


def make_caption(d, today, snaps, changed, was_published):
    """Подпись в HTML (названия очередей жирным). Лимит Telegram — 1024 символа
    видимого текста."""
    head = f"График отключений {day_name(d, today)} {d:%d.%m}, Одесса"
    if was_published and len(changed) < len(snaps):
        names = ", ".join(label(g) for g in sorted(changed, key=group_key))
        head += f"\nИзменились очереди: {names}"

    items = []                       # (название, строка с интервалами)
    for g in sorted(snaps, key=group_key):
        st = half_states(snaps[g])
        parts = (["🕯 " + x for x in runs(st, "off")]
                 + ["❓ возможно " + x for x in runs(st, "maybe")])
        items.append((f"Группа {label(g)}", "  ".join(parts) if parts else "отключений нет"))

    def build(block_sep):
        html = head + "\n\n" + block_sep.join(f"<b>{t}</b>\n{body}" for t, body in items)
        plain = head + "\n\n" + block_sep.join(f"{t}\n{body}" for t, body in items)
        return html, plain

    html, plain = build("\n\n")
    if len(plain) > 1000:
        html, plain = build("\n")
    if len(plain) > 1000:
        html = head + "\n\nВремя отключений по очередям на картинке"
    return html


def send(buf, caption):
    for entry in CHAT_IDS:
        chat_id, _, thread = entry.partition(":")
        data = {"chat_id": chat_id, "caption": caption, "parse_mode": "HTML"}
        if thread:
            data["message_thread_id"] = thread
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
            data=data, files={"photo": ("schedule.png", buf)}, timeout=30)
        r.raise_for_status()
        print("отправлено в", entry)
        buf.seek(0)


def main():
    fact = asyncio.run(fetch_fact())
    today, days = collect(fact)

    if not days:
        print("нет данных")
        return

    if os.environ.get("DRY_RUN"):
        for d in sorted(days):
            print(d, "очередей:", len(days[d]), sorted(days[d], key=group_key))
        return

    state = load_state()
    todo = plan(today, days, state)
    if not todo:
        print("без изменений")
        return

    for d, snaps, changed, was_published in todo:
        buf = draw(snaps, d, day_name(d, today), fact.update,
                   changed if was_published else set())
        send(buf, make_caption(d, today, snaps, changed, was_published))
        state[d.isoformat()] = snaps
        state = {k: v for k, v in state.items() if k >= today.isoformat()}
        save_state(state)
        print("готово:", d)


if __name__ == "__main__":
    main()
