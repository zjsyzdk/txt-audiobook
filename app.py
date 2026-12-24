# -*- coding: utf-8 -*-
"""TXT 小说转有声书 —— 本地网页版

用法：双击 启动有声小说.bat，或在命令行运行 python app.py
浏览器打开 http://127.0.0.1:8765
"""
import asyncio
import json
import os
import re
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote

import edge_tts
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

BASE = Path(__file__).resolve().parent
OUT_DIR = BASE / "audio"
CACHE_DIR = OUT_DIR / ".cache"
PORT = 8765

CONCURRENCY = 6          # 同时合成的分段数（太大容易被微软限流）
SEGMENT_CHARS = 600      # 单个分段最大字数
CHARS_PER_SECOND = 5.3   # 中文音色默认语速下大致朗读速度，用于估算时长

app = FastAPI(title="TXT 转有声小说")

# ---------------------------------------------------------------- 文本处理

NUM = r"[0-9０-９零〇一二三四五六七八九十百千万两壹贰叁肆伍陆柒捌玖拾佰仟]+"
CH_RE = re.compile(rf"第\s*{NUM}\s*[章回节話话篇]")
VOL_RE = re.compile(rf"第\s*{NUM}\s*[卷部集]")
SPECIAL_RE = re.compile(r"^(?:序章|楔子|引子|序言|自序|前言|尾声|后记|终章|終章|大结局|完本感言|番外.{0,20})$")
# 作者的话、求票、广告等，不能当成章节标题
NOTE_RE = re.compile(
    r"(求月票|月票|推荐票|求收藏|收藏|订阅|打赏|感谢|作者|码字|加更|更新|书友|QQ群|qq群|微信|公众号|"
    r"PS[:：]|ps[:：]|章节字数|字数[:：]|本章完|未完待续|点击|投票|排行榜|新书|公告|通知)"
)
AD_RE = re.compile(
    r"(www\.|http|本书由|更多小说|小说网|请记住|手机阅读|手机版|txt下载|免费下载|全文字|无弹窗|"
    r"更新最快|百度搜索|顶点|笔趣|新网址|域名|备用网址|扫描二维码|下载地址|小说网|电子书|"
    r"章节错误|举报|加入书架|投推荐票|一秒记住|收藏本站|言情|提供下载)"
)


def load_text(path: Path) -> tuple[str, str]:
    """读取 TXT，自动识别 utf-8 / gb18030 编码"""
    raw = path.read_bytes()
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", errors="replace"), "utf-8"
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace"), "utf-16"
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("gb18030", errors="replace"), "gb18030"


def clean_line(line: str) -> str:
    s = line.replace("\u3000", " ").replace("\xa0", " ").strip()
    if not s:
        return ""
    if len(s) < 120 and AD_RE.search(s):
        return ""
    # 只由标点/符号构成的行没有朗读价值
    if not re.search(r"[\u4e00-\u9fa5A-Za-z0-9]", s):
        return ""
    return s


def heading_kind(line: str) -> str:
    """判断一行是不是章节标题：返回 'chapter' / 'volume' / ''"""
    s = line.replace("\u3000", " ").strip()
    if not s or len(s) > 40:
        return ""
    if NOTE_RE.search(s):
        return ""
    if s[-1] in "，。！？；、,.;!?!":
        return ""
    if SPECIAL_RE.match(s):
        return "chapter"
    if CH_RE.search(s):
        return "chapter"
    if VOL_RE.search(s):
        return "volume"
    return ""


def parse_chapters(text: str) -> list[dict]:
    """按章节切分，返回 [{title, text, chars}]"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    chapters: list[dict] = []
    title, buf = "前言", []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            chapters.append({"title": title, "text": body, "chars": len(re.sub(r"\s", "", body))})
        buf.clear()

    for line in lines:
        kind = heading_kind(line)
        if kind == "chapter":
            flush()
            title = line.replace("\u3000", " ").strip()
            continue
        if kind == "volume":
            continue  # 分卷标题直接丢弃，避免产生空章节
        cleaned = clean_line(line)
        if cleaned:
            buf.append(cleaned)
    flush()

    # 开头的前言/简介太短就不单独成章
    if chapters and chapters[0]["title"] == "前言" and len(chapters) > 1 and chapters[0]["chars"] < 120:
        chapters.pop(0)
    return chapters


def safe_name(name: str, limit: int = 48) -> str:
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", name).strip(" .")
    s = re.sub(r"\s+", " ", s)
    return s[:limit] or "未命名"


def chapter_filename(index: int, title: str) -> str:
    return f"{index + 1:04d}_{safe_name(title)}.mp3"


def split_segments(text: str, limit: int = SEGMENT_CHARS) -> list[str]:
    parts = re.split(r"(?<=[。！？!?…；;])", text)
    segments, cur = [], ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if len(cur) + len(p) > limit and cur:
            segments.append(cur)
            cur = p
        else:
            cur += p
        while len(cur) > limit:  # 单句过长时硬切
            segments.append(cur[:limit])
            cur = cur[limit:]
    if cur.strip():
        segments.append(cur)
    return segments


# ---------------------------------------------------------------- 剧本 / 角色

NARRATOR = "旁白"
UNKNOWN_SPEAKER = "未知"

QUOTE_RE = re.compile(r'[“"「『]([^”"」』]{1,300})[”"」』]')
SPEECH_VERB = (
    r"(?:低声道|沉声道|冷声道|轻声道|淡淡道|缓缓道|开口道|解释道|补充道|追问道|反问道|喃喃道|嘀咕道|"
    r"冷笑道|苦笑道|摇头道|点头道|说道|问道|答道|回道|应道|笑道|喊道|叫道|吼道|骂道|叹道|"
    r"暗道|想道|心道|心想|暗想|回答|反问|追问|开口|接口|插嘴|嘀咕|咕哝|补充|"
    r"说|道|问|答|喊|叫|吼|骂|叹|笑)"
)
SPEECH_VERB_RE = re.compile(SPEECH_VERB)
# 名字和动词之间常插的状语，去掉后才是人名
ADVERB_STR = (
    r"(?:轻轻|淡淡|微微|冷冷|缓缓|慢慢|森然|沉声|低声|轻声|高声|大声|冷声|冷笑|苦笑|摇头|点头|皱眉|"
    r"一笑|一声|两句|一句|在旁|在一边|闻言|听后|随即|然后|当下|连忙|立刻|马上|急忙|当即|故意|"
    r"阴阴|阴森|不禁|忍不住|忽而|忽|猛|又|才|便|就|忙|也|却|只|的|着|地|了|自|暗|一|"
    r"随后|上前|接着|继续|立即|顿时|立刻|回头|转头|抬头|低头|转身|点头|摇头)"
)
ADVERB = re.compile(rf"{ADVERB_STR}$")
POST_SPEAKER_RE = re.compile(
    rf"^[，,。：:；;、\s]{{0,3}}([\u4e00-\u9fa5]{{2,4}}?)(?:{ADVERB_STR})*(?:{SPEECH_VERB})"
)
# 人名里不会有这些字
BAD_NAME_CHARS = set("的了着得地就都也又才便把被在和与对从向给让使是不没很太更最会可能要想知道说脑手眼嘴")

# 这些不是人名，识别到会跳过
NONAME = {
    "众人", "大家", "两人", "三人", "几人", "有人", "那人", "这人", "此人", "旁人", "对方", "所有",
    "男子", "女子", "少年", "少女", "青年", "老者", "老头", "声音", "弟子", "弟子们", "一时",
    "所有人", "其他人", "二人", "一人", "旁边", "心中", "心里", "嘴里", "脸上", "大汉", "中年人",
    "老人", "女人", "男人", "孩子", "众人皆", "说罢", "说完", "说完话", "说着", "中年", "黑脸",
    "妇人", "此女", "此子", "此人", "众女", "众修", "一名", "几个", "两个", "一个", "几人",
    "一边", "这名", "那名", "两名", "年轻", "美妇", "少妇", "老汉", "老妇", "怪人", "此人",
    "什么", "怎么", "这样", "那样", "自己", "我们", "你们", "他们", "她们", "现在", "已经", "如果",
    "因为", "所以", "但是", "只是", "可是", "于是", "然后", "突然", "忽然", "似乎", "好像", "一样",
    "时候", "知道", "这时", "那时", "大汉", "儒生", "童子", "丫鬟", "小厮", "青年",
    "随后", "上前", "接着", "继续", "立即", "顿时", "转身", "回头", "抬头", "低头",
    "这个", "那个", "哪个", "这些", "那些", "其中", "另外", "同时", "而且", "并且",
}

FEMALE_CHARS = set("女妈娘姐妹婆婶姨姑奶嫂妃后婷娜雪琳薇瑶妍莉芳丽倩颖晶静雅淑兰梅菊荷莲霞艳芬娟巧玲凤娥嫣娇媛灵珊琦琪妮姝婉柔珍香秀君妻妾婢奴妇娘仙芸雯璐萌佳怡悦晴萍")
MALE_CHARS = set("男爸爹爷兄弟叔伯僧侠刚强伟军勇峰杰涛明华坤鹏斌龙虎浩昊远志成豪雄武彪毅锋鑫磊铁柱根波宇博轩")
FEMALE_WORDS = ("小姐", "姑娘", "夫人", "太太", "女子", "妇人", "女人", "母亲", "妈妈", "姐姐", "妹妹",
                "师姐", "师妹", "公主", "婆婆", "妻子", "姑娘", "仙子", "师姐")
MALE_WORDS = ("先生", "公子", "少爷", "男子", "汉子", "老头", "老者", "父亲", "爸爸", "哥哥", "弟弟",
              "叔叔", "师兄", "师弟", "长老", "大侠", "少年", "老头儿", "师父", "大哥")

MALE_POOL = ["zh-CN-YunxiNeural", "zh-CN-YunxiaNeural", "zh-CN-YunjianNeural", "zh-CN-YunyangNeural"]
FEMALE_POOL = ["zh-CN-XiaoxiaoNeural", "zh-CN-XiaoyiNeural", "zh-CN-liaoning-XiaobeiNeural",
               "zh-CN-shaanxi-XiaoniNeural"]
NARRATION_DEFAULT = "zh-CN-YunjianNeural"


def make_name_re(names) -> re.Pattern | None:
    if not names:
        return None
    return re.compile("|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)))


def _name_before_quote(pre: str) -> str | None:
    """引号前文：剥掉说话动词和状语，剩下的尾部就是说话人"""
    s = pre
    found = False
    for _ in range(4):
        s = re.sub(r"[，,：:；;、\s\"”’」』\)）]+$", "", s)
        hit = re.search(rf"{SPEECH_VERB}$", s)
        if not hit or hit.start() == 0:
            break
        s = s[:hit.start()]
        found = True
        for _ in range(4):  # 剥状语：墨大夫|森然|说道
            adv = ADVERB.search(s)
            if adv and adv.start() > 0:
                s = s[:adv.start()]
            else:
                break
    if not found:
        return None
    tail = re.sub(r"[^\u4e00-\u9fa5]", " ", s).split()
    if not tail:
        return None
    cand = tail[-1]
    if 2 <= len(cand) <= 4 and not (set(cand) & BAD_NAME_CHARS) and cand not in NONAME:
        return cand
    return None


def _looks_like_name(tok: str, sample: str) -> bool:
    """真名字后面跟的内容五花八门；状语/成语后面基本只跟“道、说、地、的”"""
    idxs = []
    i = sample.find(tok)
    while i >= 0 and len(idxs) < 40:
        idxs.append(i)
        i = sample.find(tok, i + 1)
    if len(idxs) < 5:
        return False
    nxt: dict[str, int] = {}
    for i in idxs:
        ch = sample[i + len(tok): i + len(tok) + 1]
        nxt[ch] = nxt.get(ch, 0) + 1
    if len(nxt) < 4:
        return False
    return max(nxt.values()) / len(idxs) <= 0.6


def _object_like(tok: str, sample: str) -> bool:
    """真名会出现在“对/向/和/把/被 + 名字”或“名字+的”这类位置，状语不会"""
    for pre in ("对", "向", "和", "与", "把", "被", "给", "让", "替", "跟", "跟"):
        if (pre + tok) in sample:
            return True
    return False


def build_name_dict(chapters: list[dict]) -> dict[str, int]:
    """第一遍：只从引号紧邻的位置提取说话人候选，再用词频校验过滤成语/状语"""
    cands: dict[str, int] = {}
    chunks = []
    for ch in chapters:
        text = ch["text"]
        chunks.append(text)
        for line in text.split("\n"):
            if "“" not in line and '"' not in line and "「" not in line:
                continue
            for m in QUOTE_RE.finditer(line):
                name = _name_before_quote(line[max(0, m.start() - 18):m.start()])
                if name:
                    cands[name] = cands.get(name, 0) + 1
                hit = POST_SPEAKER_RE.match(line[m.end():m.end() + 26])
                if hit:
                    name = hit.group(1)
                    if not (set(name) & BAD_NAME_CHARS) and name not in NONAME:
                        cands[name] = cands.get(name, 0) + 1

    full = "\n".join(chunks)
    sample = full[:1500000]
    names: dict[str, int] = {}
    top = sorted(cands.items(), key=lambda x: -x[1])[:600]
    for tok, speech in top:
        if tok.endswith(("的", "地", "然", "着", "了", "声", "色", "笑")):
            continue
        if re.search(r"(老者|少妇|少女|汉子|妇人|那名|一名|此人|青年|中年|老头|大汉|儒生|童子|丫鬟|小厮|美妇)", tok):
            continue
        # “韩立轻”“韩立微”这类是把状语粘在名字后面，归并到已有名字
        if any(tok.startswith(n) and len(tok) - len(n) <= 2 for n in names):
            continue
        total = full.count(tok)
        # 真名遍布正文；成语几乎只出现在“说道”前
        if total >= 8 and speech / max(total, 1) <= 0.6 and _looks_like_name(tok, sample) \
                and _object_like(tok, sample):
            names[tok] = speech
    return names


def parse_line(line: str, name_re: re.Pattern | None = None) -> list[dict]:
    """把一段文字拆成 旁白 / 对白 台词"""
    line = line.strip()
    if not line:
        return []
    matches = list(QUOTE_RE.finditer(line))
    if not matches:
        return [{"speaker": NARRATOR, "text": line}]

    out, pos, last = [], 0, None
    for m in matches:
        narr = line[pos:m.start()].strip(" ，,。、：:；;")
        if narr:
            out.append({"speaker": NARRATOR, "text": narr})
        speaker = _attribution(line, m, name_re) or last
        if speaker:
            last = speaker
        out.append({"speaker": speaker or UNKNOWN_SPEAKER, "text": m.group(1).strip()})
        pos = m.end()
    tail = line[pos:].strip(" ，,。、：:；;")
    if tail:
        out.append({"speaker": NARRATOR, "text": tail})
    return out


def _attribution(line: str, m, name_re: re.Pattern | None) -> str | None:
    if not name_re:
        return None
    before = line[max(0, m.start() - 50):m.start()]
    if SPEECH_VERB_RE.search(before):
        hits = [(before.rfind(n), n) for n in name_re.findall(before)]
        if hits:
            return max(hits)[1]
    after = line[m.end():m.end() + 50]
    verb = SPEECH_VERB_RE.search(after)
    if verb:
        seg = after[:verb.start()]
        hits = [(seg.find(n), n) for n in name_re.findall(seg)]
        if hits:
            return min(hits)[1]
    return None


def parse_script(text: str, name_re: re.Pattern | None = None) -> list[dict]:
    out = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        out.extend(parse_line(line, name_re))
    return out


def _pronoun_bias(name: str, sample: str, limit: int = 300) -> tuple[int, int]:
    """看名字附近出现的“她/他”等，判断性别倾向"""
    fem = male = 0
    i = 0
    for _ in range(limit):
        j = sample.find(name, i)
        if j < 0:
            break
        win = sample[j + len(name): j + len(name) + 14]
        fem += win.count("她") + win.count("姑娘") + win.count("小姐") + win.count("夫人")
        male += win.count("他") + win.count("公子") + win.count("少年") + win.count("汉子")
        i = j + len(name)
    return fem, male


def guess_gender(name: str, fem_near: int, male_near: int) -> str:
    score = 0
    for ch in name:
        if ch in FEMALE_CHARS:
            score += 3
        if ch in MALE_CHARS:
            score -= 3
    for w in FEMALE_WORDS:
        if w in name:
            score += 4
    for w in MALE_WORDS:
        if w in name:
            score -= 4
    diff = fem_near - male_near
    score += max(-6, min(6, 2 * diff))
    if score >= 3:
        return "女"
    if score <= -3:
        return "男"
    return "未知"


def _global_cast_path() -> Path:
    return CACHE_DIR / "global_cast.json"


def load_global_cast() -> dict:
    p = _global_cast_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_global_cast(data: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _global_cast_path().write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def cast_path(book: str) -> Path:
    return out_dir(book) / ".cast.json"


def build_cast(book: str, chapters: list[dict], force: bool = False) -> dict:
    """扫描全书识别角色 → 性别 → 分配音色；已有记录则直接沿用"""
    p = cast_path(book)
    if p.exists() and not force:
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass

    names = build_name_dict(chapters)
    name_re = make_name_re(names.keys())

    stats: dict[str, int] = {}
    for ch in chapters:
        for line in ch["text"].split("\n"):
            if "“" not in line and '"' not in line and "「" not in line:
                continue
            for ln in parse_line(line, name_re):
                sp = ln["speaker"]
                if sp in (NARRATOR, UNKNOWN_SPEAKER):
                    continue
                stats[sp] = stats.get(sp, 0) + 1

    sample = "\n".join(c["text"] for c in chapters[:40])[:200000]
    global_cast = load_global_cast()

    rows = []
    for name, cnt in stats.items():
        if cnt < 2:
            continue
        fem, male = _pronoun_bias(name, sample)
        gender = guess_gender(name, fem, male)
        row = {"name": name, "count": cnt, "gender": gender, "voice": "", "locked": False, "ignored": False}
        known = global_cast.get(name)
        if known and known.get("locked"):
            row["gender"] = known.get("gender", gender)
            row["voice"] = known.get("voice", "")
            row["locked"] = True
        rows.append(row)

    rows.sort(key=lambda r: -r["count"])
    rows = rows[:120]

    used: dict[str, int] = {}
    for r in rows:
        if r["voice"]:
            used[r["voice"]] = used.get(r["voice"], 0) + 1
            continue
        pool = FEMALE_POOL if r["gender"] == "女" else MALE_POOL
        pool = [v for v in pool if v != NARRATION_DEFAULT] or pool
        best = min(pool, key=lambda v: used.get(v, 0))
        used[best] = used.get(best, 0) + 1
        r["voice"] = best

    cast = {
        "book": book,
        "narration_voice": NARRATION_DEFAULT,
        "unknown_voice": NARRATION_DEFAULT,
        "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "characters": rows,
    }
    save_cast(book, cast)
    return cast


def save_cast(book: str, cast: dict) -> None:
    out_dir(book)
    cast_path(book).write_text(json.dumps(cast, ensure_ascii=False, indent=1), encoding="utf-8")


_cast_cache: dict[str, dict] = {}


def get_cast(book: str, chapters: list[dict], force: bool = False) -> dict:
    if force:
        _cast_cache.pop(book, None)
    if book not in _cast_cache:
        _cast_cache[book] = build_cast(book, chapters, force)
    return _cast_cache[book]


# ---------------------------------------------------------------- 书籍索引

def book_files() -> list[Path]:
    return sorted(BASE.glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)


def find_book(name: str) -> Path:
    for p in book_files():
        if p.name == name:
            return p
    raise HTTPException(404, "找不到这本书")


_parse_cache: dict[str, tuple[float, list[dict], str]] = {}


def book_chapters(path: Path) -> tuple[list[dict], str]:
    mtime = path.stat().st_mtime
    hit = _parse_cache.get(path.name)
    if hit and hit[0] == mtime:
        return hit[1], hit[2]
    text, enc = load_text(path)
    chapters = parse_chapters(text)
    _parse_cache[path.name] = (mtime, chapters, enc)
    return chapters, enc


def out_dir(book: str) -> Path:
    d = OUT_DIR / safe_name(Path(book).stem, 60)
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------- 合成任务

STATE = {
    "running": False,
    "stop": False,
    "book": None,
    "voice": None,
    "total": 0,
    "done": 0,
    "failed": 0,
    "skipped": 0,
    "started_at": 0.0,
    "current": [],
    "finished": [],
    "errors": [],
    "outdir": "",
    "message": "",
    "multi": False,
}

E = edge_tts
MP3_BYTES_PER_SEC = 6000  # edge-tts 固定输出 24kHz / 48kbps 单声道 CBR，用于换算每段时间


async def tts_segment(text: str, voice: str, rate: str, volume: str, pitch: str,
                      sem: asyncio.Semaphore) -> tuple[bytes, list[dict]]:
    """合成一段文本，同时返回句级时间戳（供 LRC 用）"""
    last_err = None
    for attempt in range(4):
        try:
            async with sem:
                comm = E.Communicate(text, voice, rate=rate, volume=volume, pitch=pitch)
                buf = bytearray()
                marks: list[dict] = []
                async for chunk in comm.stream():
                    if chunk["type"] == "audio":
                        buf.extend(chunk["data"])
                    elif chunk["type"] in ("SentenceBoundary", "WordBoundary"):
                        marks.append({
                            "offset": chunk.get("offset", 0) / 10_000_000,   # 100ns → 秒
                            "text": chunk.get("text", ""),
                        })
            if buf:
                return bytes(buf), marks
            last_err = RuntimeError("音色返回了空音频")
        except Exception as exc:  # 网络抖动时重试
            last_err = exc
        await asyncio.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"合成失败：{last_err}")


async def tts_bytes(text: str, voice: str, rate: str, volume: str, pitch: str,
                    sem: asyncio.Semaphore) -> bytes:
    audio, _ = await tts_segment(text, voice, rate, volume, pitch, sem)
    return audio


def build_units(ch: dict, opts: dict, cast_map: dict, narr_voice: str,
                unknown_voice: str, name_re: re.Pattern | None) -> list[dict]:
    """把一个章节拆成“朗读单元”：多角色模式按台词，单角色模式按段落"""
    if not opts.get("multi_voice"):
        return [{"speaker": NARRATOR, "text": p, "voice": opts["voice"]}
                for p in ch["text"].split("\n") if p.strip()]

    units: list[dict] = []
    for ln in parse_script(ch["text"], name_re):
        text = ln["text"].strip()
        if not text:
            continue
        speaker = ln["speaker"]
        if units and units[-1]["speaker"] == speaker:
            units[-1]["text"] += "，" + text
            continue
        voice = narr_voice if speaker == NARRATOR else cast_map.get(speaker, unknown_voice)
        units.append({"speaker": speaker, "text": text, "voice": voice})
    return units


async def synth_units(units: list[dict], opts: dict, path: Path) -> list[tuple[float, str, str]]:
    """并发合成所有分段，按顺序拼接成 mp3，并返回字幕时间轴"""
    jobs = []
    for idx, u in enumerate(units):
        for seg in split_segments(u["text"]):
            jobs.append((idx, u["voice"], seg))

    sem = asyncio.Semaphore(CONCURRENCY)
    results = await asyncio.gather(
        *[tts_segment(seg, voice, opts["rate"], opts["volume"], opts["pitch"], sem)
          for _, voice, seg in jobs]
    )

    tmp = path.with_suffix(".part")
    cursor = 0
    subs: list[tuple[float, str, str]] = []
    with open(tmp, "wb") as f:
        for (idx, _voice, seg), (audio, marks) in zip(jobs, results):
            start = cursor / MP3_BYTES_PER_SEC
            f.write(audio)
            cursor += len(audio)
            speaker = units[idx]["speaker"]
            if marks:
                for mk in marks:
                    if mk["text"].strip():
                        subs.append((start + mk["offset"], speaker, mk["text"].strip()))
            else:
                subs.append((start, speaker, seg))
    tmp.replace(path)
    subs.sort(key=lambda x: x[0])
    return subs


def lrc_timestamp(seconds: float) -> str:
    seconds = max(0.0, seconds)
    minutes = int(seconds // 60)
    return f"[{minutes:02d}:{seconds - minutes * 60:05.2f}]"


def write_lrc(path: Path, title: str, book: str, subs: list[tuple[float, str, str]]) -> None:
    lines = [
        f"[ti:{title}]",
        f"[ar:{book}]",
        "[by:TXT转有声书]",
        "",
    ]
    for start, speaker, text in subs:
        clean = re.sub(r"[\r\n]+", " ", text).strip()
        if not clean:
            continue
        prefix = "" if speaker == NARRATOR else f"{speaker}："
        lines.append(f"{lrc_timestamp(start)}{prefix}{clean}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def run_job(book: str, indices: list[int], opts: dict) -> None:
    path = find_book(book)
    chapters, _ = book_chapters(path)
    target = out_dir(book)
    STATE.update(running=True, stop=False, book=book, voice=opts["voice"], total=len(indices),
                 done=0, failed=0, skipped=0, started_at=time.time(), current=[], finished=[],
                 errors=[], outdir=str(target), message="开始转换", multi=bool(opts.get("multi_voice")))

    cast_map, narr_voice, unknown_voice, name_re = {}, opts["voice"], opts["voice"], None
    if opts.get("multi_voice"):
        STATE["message"] = "正在识别角色…"
        cast = get_cast(book, chapters)
        narr_voice = cast.get("narration_voice") or NARRATION_DEFAULT
        unknown_voice = cast.get("unknown_voice") or NARRATION_DEFAULT
        cast_map = {c["name"]: c["voice"] for c in cast["characters"]
                    if c.get("voice") and not c.get("ignored")}
        name_re = make_name_re(cast_map.keys())
        STATE["message"] = "开始转换"

    for idx in indices:
        if STATE["stop"]:
            STATE["message"] = "已停止"
            break
        ch = chapters[idx]
        fname = chapter_filename(idx, ch["title"])
        fpath = target / fname
        STATE["current"] = [fname]
        if opts.get("skip_existing") and fpath.exists() and fpath.stat().st_size > 0:
            STATE["skipped"] += 1
            STATE["done"] += 1
            STATE["finished"].append({"index": idx, "file": fname, "status": "skipped"})
            continue
        try:
            units = build_units(ch, opts, cast_map, narr_voice, unknown_voice, name_re)
            subs = await synth_units(units, opts, fpath)
            if opts.get("lrc"):
                write_lrc(fpath.with_suffix(".lrc"), ch["title"], Path(book).stem, subs)
            STATE["done"] += 1
            STATE["finished"].append({"index": idx, "file": fname, "status": "ok",
                                      "lrc": bool(opts.get("lrc"))})
        except Exception as exc:
            STATE["failed"] += 1
            STATE["done"] += 1
            STATE["errors"].append({"index": idx, "title": ch["title"], "error": str(exc)})
            STATE["finished"].append({"index": idx, "file": fname, "status": "failed"})
        STATE["message"] = f"已完成 {STATE['done']}/{STATE['total']}"
    STATE["running"] = False
    STATE["current"] = []
    if not STATE["stop"]:
        STATE["message"] = f"全部完成，成功 {STATE['done'] - STATE['failed'] - STATE['skipped']} 章，跳过 {STATE['skipped']} 章，失败 {STATE['failed']} 章"


# ---------------------------------------------------------------- 接口

@app.get("/", response_class=HTMLResponse)
def index():
    page = BASE / "index.html"
    if not page.exists():
        return HTMLResponse("<h1>缺少 index.html</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"))


@app.get("/api/books")
def api_books():
    items = []
    for p in book_files():
        try:
            chapters, enc = book_chapters(p)
            d = OUT_DIR / safe_name(p.stem, 60)
            made = len(list(d.glob("*.mp3"))) if d.exists() else 0
            items.append({
                "name": p.name,
                "size": p.stat().st_size,
                "encoding": enc,
                "chapters": len(chapters),
                "chars": sum(c["chars"] for c in chapters),
                "done": made,
            })
        except Exception as exc:
            items.append({"name": p.name, "size": p.stat().st_size, "error": str(exc), "chapters": 0, "done": 0})
    return {"books": items, "busy": STATE["running"]}


@app.get("/api/chapters")
def api_chapters(name: str):
    path = find_book(name)
    chapters, enc = book_chapters(path)
    d = OUT_DIR / safe_name(path.stem, 60)
    rows = []
    for i, c in enumerate(chapters):
        fname = chapter_filename(i, c["title"])
        f = d / fname
        lf = d / Path(fname).with_suffix(".lrc").name
        rows.append({
            "index": i,
            "title": c["title"],
            "chars": c["chars"],
            "file": fname,
            "exists": f.exists() and f.stat().st_size > 0,
            "lrc": lf.exists() and lf.stat().st_size > 0,
            "size": f.stat().st_size if f.exists() else 0,
        })
    return {
        "name": name,
        "encoding": enc,
        "outdir": str(d),
        "chapters": rows,
        "total_chars": sum(r["chars"] for r in rows),
        "est_minutes": round(sum(r["chars"] for r in rows) / CHARS_PER_SECOND / 60),
    }


@app.get("/api/voices")
def api_voices():
    cache = CACHE_DIR / "voices.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    data = asyncio.run(_fetch_voices())
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return data


async def _fetch_voices():
    labels = {
        "zh-CN-XiaoxiaoNeural": "晓晓 · 女声 · 温柔自然",
        "zh-CN-XiaoyiNeural": "晓伊 · 女声 · 年轻活泼",
        "zh-CN-YunxiNeural": "云希 · 男声 · 少年感（推荐）",
        "zh-CN-YunjianNeural": "云健 · 男声 · 沉稳厚重",
        "zh-CN-YunyangNeural": "云扬 · 男声 · 播音腔",
        "zh-CN-YunxiaNeural": "云夏 · 男声 · 少年",
        "zh-CN-liaoning-XiaobeiNeural": "晓北 · 女声 · 东北话",
        "zh-CN-shaanxi-XiaoniNeural": "晓妮 · 女声 · 陕西话",
        "zh-HK-HiuMaanNeural": "曉曼 · 女声 · 粤语",
        "zh-TW-HsiaoChenNeural": "曉臻 · 女声 · 台湾腔",
    }
    voices = []
    try:
        raw = await edge_tts.list_voices()
        for v in raw:
            name = v["ShortName"]
            if not name.startswith("zh-"):
                continue
            voices.append({
                "id": name,
                "label": labels.get(name, f"{v.get('FriendlyName', name)} · {v.get('Gender', '')}"),
                "locale": v.get("Locale", ""),
                "gender": v.get("Gender", ""),
            })
    except Exception:
        voices = [{"id": k, "label": v, "locale": "zh-CN", "gender": ""} for k, v in labels.items()]
    order = {k: i for i, k in enumerate(labels)}
    voices.sort(key=lambda x: (0 if x["locale"] == "zh-CN" else 1, order.get(x["id"], 99), x["id"]))
    return {"voices": voices, "updated": time.strftime("%Y-%m-%d %H:%M")}


@app.post("/api/start")
async def api_start(payload: dict):
    if STATE["running"]:
        raise HTTPException(400, "已有任务在运行")
    name = payload.get("book") or ""
    path = find_book(name)
    chapters, _ = book_chapters(path)
    if not chapters:
        raise HTTPException(400, "没有解析到章节")
    indices = payload.get("indices")
    if indices is None:
        indices = list(range(len(chapters)))
    indices = [i for i in indices if 0 <= i < len(chapters)]
    if not indices:
        raise HTTPException(400, "没有选择章节")
    if payload.get("only_missing"):
        d = OUT_DIR / safe_name(path.stem, 60)
        indices = [i for i in indices if not (d / chapter_filename(i, chapters[i]["title"])).exists()]
        if not indices:
            raise HTTPException(400, "所选章节都已经被转换过了")
    opts = {
        "voice": payload.get("voice") or "zh-CN-YunxiNeural",
        "rate": payload.get("rate") or "+0%",
        "volume": payload.get("volume") or "+0%",
        "pitch": payload.get("pitch") or "+0Hz",
        "skip_existing": bool(payload.get("only_missing")),
        "multi_voice": bool(payload.get("multi_voice")),
        "lrc": payload.get("lrc", True) is not False,
    }
    asyncio.create_task(run_job(name, indices, opts))
    return {"ok": True, "count": len(indices)}


@app.post("/api/stop")
def api_stop():
    STATE["stop"] = True
    STATE["message"] = "正在停止…"
    return {"ok": True}


@app.get("/api/status")
def api_status():
    elapsed = time.time() - STATE["started_at"] if STATE["running"] else 0
    return {**STATE, "elapsed": round(elapsed)}


@app.get("/api/preview")
async def api_preview(voice: str = "zh-CN-YunxiNeural", rate: str = "+0%",
                      text: str = "这是试听效果，故事，就从这里开始讲起。"):
    from fastapi.responses import Response
    audio = await tts_bytes(text[:200], voice, rate, "+0%", "+0Hz", asyncio.Semaphore(1))
    return Response(audio, media_type="audio/mpeg")


# ---------------------------------------------------------------- 剧本 / 角色接口

@app.get("/api/cast")
def api_cast(name: str, refresh: int = 0):
    path = find_book(name)
    chapters, _ = book_chapters(path)
    cast = get_cast(name, chapters, force=bool(refresh))
    return cast


@app.post("/api/cast")
def api_cast_save(payload: dict):
    name = payload.get("book") or ""
    path = find_book(name)
    chapters, _ = book_chapters(path)
    cast = get_cast(name, chapters)
    before = {c["name"]: c for c in cast["characters"]}
    global_cast = load_global_cast()

    for item in payload.get("characters", []):
        cname = item.get("name")
        if cname not in before:
            continue
        row = before[cname]
        new_gender, new_voice = item.get("gender"), item.get("voice")
        if new_gender in ("男", "女", "未知") and new_gender != row["gender"]:
            row["gender"] = new_gender
            row["locked"] = True
        if new_voice and new_voice != row["voice"]:
            row["voice"] = new_voice
            row["locked"] = True
        if "ignored" in item:
            row["ignored"] = bool(item["ignored"])
        if row.get("locked"):
            global_cast[cname] = {"gender": row["gender"], "voice": row["voice"], "locked": True}

    if payload.get("narration_voice"):
        cast["narration_voice"] = payload["narration_voice"]
    if payload.get("unknown_voice"):
        cast["unknown_voice"] = payload["unknown_voice"]

    cast["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_cast(name, cast)
    _cast_cache[name] = cast
    save_global_cast(global_cast)
    return cast


@app.get("/api/script")
def api_script(name: str, index: int = 0):
    path = find_book(name)
    chapters, _ = book_chapters(path)
    if not (0 <= index < len(chapters)):
        raise HTTPException(400, "章节序号无效")
    cast = get_cast(name, chapters)
    cmap = {c["name"]: c for c in cast["characters"]}
    name_re = make_name_re(cmap.keys())
    lines = []
    for ln in parse_script(chapters[index]["text"], name_re):
        sp = ln["speaker"]
        row = cmap.get(sp)
        if row and row.get("ignored"):
            voice = cast["unknown_voice"]
        elif row:
            voice = row["voice"]
        else:
            voice = cast["unknown_voice"]
        lines.append({
            "speaker": sp,
            "text": ln["text"],
            "gender": row["gender"] if row else ("—" if sp == NARRATOR else "未知"),
            "voice": cast["narration_voice"] if sp == NARRATOR else voice,
        })
    return {"title": chapters[index]["title"], "index": index, "lines": lines,
            "speakers": sorted({l["speaker"] for l in lines})}


@app.get("/api/script/export")
def api_script_export(name: str, index: int = 0):
    from fastapi.responses import PlainTextResponse
    path = find_book(name)
    chapters, _ = book_chapters(path)
    if not (0 <= index < len(chapters)):
        raise HTTPException(400, "章节序号无效")
    cast = get_cast(name, chapters)
    cmap = {c["name"]: c for c in cast["characters"]}
    name_re = make_name_re(cmap.keys())
    buf = [chapters[index]["title"], ""]
    for ln in parse_script(chapters[index]["text"], name_re):
        sp = ln["speaker"]
        tag = sp if sp == NARRATOR else f"{sp}（{cmap.get(sp, {}).get('gender', '未知')}）"
        buf.append(f"{tag}：{ln['text']}")
    body = "\n".join(buf)
    fname = f"{index + 1:04d}_{safe_name(chapters[index]['title'])}.txt"
    return PlainTextResponse(body, media_type="text/plain; charset=utf-8",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"})


@app.get("/api/lrc")
def api_lrc(name: str, index: int = 0):
    """返回某章已生成的 LRC 内容"""
    path = find_book(name)
    chapters, _ = book_chapters(path)
    if not (0 <= index < len(chapters)):
        raise HTTPException(400, "章节序号无效")
    d = OUT_DIR / safe_name(path.stem, 60)
    lf = d / Path(chapter_filename(index, chapters[index]["title"])).with_suffix(".lrc").name
    if not lf.exists():
        raise HTTPException(404, "该章还没有生成字幕")
    return {"title": chapters[index]["title"], "text": lf.read_text(encoding="utf-8")}


@app.get("/api/open")
def api_open(name: str = ""):
    target = out_dir(name) if name else OUT_DIR
    target.mkdir(parents=True, exist_ok=True)
    os.startfile(str(target))  # noqa: S606  仅本机使用
    return {"ok": True, "path": str(target)}


@app.post("/api/delete")
def api_delete(payload: dict):
    """删除某章已生成的音频"""
    name = payload.get("book", "")
    path = find_book(name)
    chapters, _ = book_chapters(path)
    d = OUT_DIR / safe_name(path.stem, 60)
    idx = int(payload.get("index", -1))
    if not (0 <= idx < len(chapters)):
        raise HTTPException(400, "章节序号无效")
    f = d / chapter_filename(idx, chapters[idx]["title"])
    if f.exists():
        f.unlink()
    return {"ok": True}


@app.get("/audio/{book}/{fname}")
def api_audio(book: str, fname: str, request: Request):
    d = (OUT_DIR / safe_name(book, 60)).resolve()
    f = (d / fname).resolve()
    if d not in f.parents or not f.exists():
        raise HTTPException(404, "文件不存在")
    if f.suffix.lower() == ".lrc":
        return FileResponse(f, media_type="text/plain; charset=utf-8")
    return FileResponse(f, media_type="audio/mpeg", headers={"Accept-Ranges": "bytes"})


@app.get("/api/log")
def api_log():
    return JSONResponse({"message": STATE["message"], "errors": STATE["errors"][-20:]})


if __name__ == "__main__":
    import socket
    import threading

    OUT_DIR.mkdir(exist_ok=True)
    CACHE_DIR.mkdir(exist_ok=True)

    def open_when_ready():
        for _ in range(80):
            try:
                with socket.create_connection(("127.0.0.1", PORT), timeout=0.3):
                    break
            except OSError:
                time.sleep(0.3)
        webbrowser.open(f"http://127.0.0.1:{PORT}")

    if not os.environ.get("TTS_NO_BROWSER"):
        threading.Thread(target=open_when_ready, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
