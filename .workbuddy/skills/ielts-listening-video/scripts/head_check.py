#!/usr/bin/env python3
"""句首多余音验收（出片后音轨质检，qa_check / tail_check / subtitle_hold_check 之外的补充项）。

背景：2026-11-20 用户要求「句首不要有多余的音」。tail_check.py 只查句尾，
本脚本查句首——每个正文片段开头是否吞入前一句尾音 / 硬切 / 咔哒声。

数据流：03_rebuild_audio.py 用 faster-whisper 词级 start 作句首、逐句 ffmpeg -ss 切片。
start 若落在前一句仍有人声处，会把前句尾音切进本句开头（听感=句首多一截音）；
start 若正好是元音/辅音满幅起点且无渐入，也是硬切嫌疑。健康成片应「静音/渐入起音」。

检查三项（2026-11-20 实测校准，非放宽成片标准）：
  1. 句首前静音隔离（主判据）：每个 repeat==0 事件，检查成片 start 前 40ms RMS。
     吞入前句尾音的物理特征是「本句开头与前句语音连续、无静音间隔」；健康切片
     start 前必有静音（片段间 sent_gap，从静音切入本句起音）。
     start 前 40ms RMS > 0.02 视为「前段语音贴到本句开头」→ BLOCK。
     实测健康片（c15 T1P1/P3）所有句首前 200ms RMS 均为 0.0000。
  2. 成片句首音量（仅 WARN 统计）：head_ratio = RMS(start,start+0.04)/RMS(句中稳定段)。
     重读词起音（"My cousins..." / "Performances..."）本就响，head_ratio 可达 3.67，
     但前面有静音隔离就不是吞音，故只统计不 BLOCK（类比 tail 淡出豁免）。
  3. 原音频 start 前 300ms 有前句尾音（WARN 明细）：正确切分应隔离在上一片段，
     结合第 1 项成片静音隔离确认未吞入。

BLOCK 判据：成片 start 前 40ms 非静音（>0.02）的句子 >0。
用法：
  head_check.py --root <项目根> --stem c15_test1_part1
  head_check.py --root <项目根> --stem c15_test1_part1 --data /tmp/xxx --audio resource/xxx.mp3 --mp4 out/xxx.mp4
退出码：0 = PASS、2 = BLOCK、1 = 脚本异常。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[4]

SR = 16000
HEAD_WIN = 0.04           # 句首 40ms（音量统计）
RAMP_WIN = 0.10           # 句首 40~100ms
BODY_START = 0.15          # 句中稳定段起点
BODY_MAX = 2.0             # 句中稳定段最长取样
PRE_SIL_WIN = 0.04         # 成片 start 前静音检查窗
PRE_SIL_THR = 0.02         # 前 40ms RMS 超过此值 = 前段语音贴到句首 → BLOCK
PREROLL_WIN = 0.30         # 原音频 start 前扫描窗
PREROLL_WARN_RATIO = 0.35  # 原音频前句尾音紧邻 WARN 阈值


def load_pcm(path, ffmpeg, sr=SR):
    import numpy as np
    raw = subprocess.check_output(
        [ffmpeg, "-v", "error", "-i", str(path), "-f", "f32le",
         "-ac", "1", "-ar", str(sr), "-"],
        stderr=subprocess.DEVNULL,
    )
    return np.frombuffer(raw, dtype="<f4")


def rms(x, t0, t1):
    import numpy as np
    i0, i1 = max(0, int(t0 * SR)), min(len(x), int(t1 * SR))
    if i1 <= i0:
        return 0.0
    s = x[i0:i1]
    return float(np.sqrt(np.mean(s * s)))


def main() -> int:
    ap = argparse.ArgumentParser(description="句首多余音验收")
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    ap.add_argument("--stem", required=True)
    ap.add_argument("--data", default=None)
    ap.add_argument("--audio", default=None)
    ap.add_argument("--mp4", default=None)
    args = ap.parse_args()

    root = Path(args.root).resolve()
    data = Path(args.data).resolve() if args.data else root / "ielts-video" / "data"
    audio = Path(args.audio).resolve() if args.audio else root / "resource" / f"{args.stem}.mp3"
    mp4 = Path(args.mp4).resolve() if args.mp4 else root / "ielts-video" / "out" / f"{args.stem}.mp4"

    ffmpeg = "ffmpeg"
    for p in (audio, mp4, data / "timeline.json"):
        if not p.exists():
            print(f"[错误] 文件不存在：{p}", file=sys.stderr)
            return 1

    tl = json.loads((data / "timeline.json").read_text(encoding="utf-8"))
    events = [e for e in tl.get("events", []) if e.get("repeat") == 0 and e.get("start") is not None]
    if not events:
        print("[错误] timeline 无 repeat==0 事件", file=sys.stderr)
        return 1

    film = load_pcm(mp4, ffmpeg)
    orig = load_pcm(audio, ffmpeg)

    # 读题说明段在成片时间轴上的结束点。正文首句若紧接说明段（start≈instr.end），
    # 其 start 前 40ms 的能量是「说明段最后一句话的正常尾音」，不是吞入前句。
    # 剑14 c14_test1_part1 实证：idx1/idx8 前有短句被过滤、并入说明段播放，
    # 说明段语音连续到 end、正文紧接其后，head 前 40ms 有能量属正常衔接。
    instr_ends = [float(ie["end"]) for ie in tl.get("instruction_events", [])
                  if ie.get("end") is not None]
    INSTR_ADJ_THR = 0.05   # start 与说明段 end 相差小于此值视为紧邻

    film_rows = []
    for e in events:
        st, en = e["start"], e["end"]
        body = rms(film, st + BODY_START, min(en - 0.10, st + BODY_MAX))
        if body <= 0:
            continue
        head = rms(film, st, st + HEAD_WIN)
        ramp = rms(film, st + HEAD_WIN, st + RAMP_WIN)
        # 主判据：成片 start 前 40ms 是否静音（吞音 = 前段语音贴到句首）
        pre_sil = rms(film, st - PRE_SIL_WIN, st)
        adj_instr = any(abs(st - ie) <= INSTR_ADJ_THR for ie in instr_ends)
        film_rows.append({
            "idx": e.get("sentence_index"), "t": st,
            "head": head / body, "ramp": ramp / body, "pre": pre_sil,
            "adj_instr": adj_instr,
            "text": e.get("text", "")[:46],
        })

    # 紧邻说明段结尾的句子：句首前能量是读题尾音，非吞音 → 记 WARN 不 BLOCK
    head_cuts = [r for r in film_rows if r["pre"] > PRE_SIL_THR and not r["adj_instr"]]
    instr_adj = [r for r in film_rows if r["pre"] > PRE_SIL_THR and r["adj_instr"]]
    ramp_up = [r for r in film_rows if r["ramp"] > r["head"] * 1.3]
    loud_heads = [r for r in film_rows if r["head"] > 0.85]  # 仅统计，WARN
    med_head = sorted(r["head"] for r in film_rows)[len(film_rows) // 2]
    med_pre = sorted(r["pre"] for r in film_rows)[len(film_rows) // 2]

    # 原音频前句尾音紧邻（WARN 明细）
    orig_warn = []
    for e in events:
        st, en = e["start"], e["end"]
        body = rms(orig, st + BODY_START, min(en - 0.10, st + BODY_MAX))
        if body <= 0:
            continue
        pre = rms(orig, st - PREROLL_WIN, st)
        if pre / body > PREROLL_WARN_RATIO:
            orig_warn.append((e.get("sentence_index"), st, round(pre / body, 2), e.get("text", "")[:42]))

    print("=" * 64)
    print(f" 句首多余音验收  {args.stem}")
    print(f" 成片: {mp4}")
    print("-" * 64)
    print(f" 参与句数 {len(film_rows)}")
    print(f" [1] 成片句首前 40ms 非静音（>{PRE_SIL_THR}，吞音）: {len(head_cuts)} 句"
          f"{'（BLOCK）' if head_cuts else ''}")
    print(f"      start 前 RMS 中位 {med_pre:.4f}")
    if instr_adj:
        print(f" [1b] 紧邻读题说明段结尾（前 40ms 为读题尾音，非吞音）: {len(instr_adj)} 句"
              f"（WARN 豁免）")
        for r in sorted(instr_adj, key=lambda r: -r["pre"])[:10]:
            print(f"       idx={r['idx']:>3} t={r['t']:7.2f} pre40={r['pre']:.4f} | {r['text']}")
    print(f" [2] 成片句首音量 head_ratio>0.85: {len(loud_heads)} 句（重读起音，仅 WARN 不拦）")
    print(f"      head_ratio 中位 {med_head:.3f}；句首渐入 {len(ramp_up)}/{len(film_rows)}（统计）")
    print(f" [3] 原音频 start 前 300ms 有前句尾音（>{PREROLL_WARN_RATIO}）: {len(orig_warn)} 句"
          f"（WARN，正确切分应隔离）")
    for idx, t, ratio, text in orig_warn[:8]:
        print(f"       idx={idx:>3} start={t:7.2f} pre_ratio={ratio:.2f} | {text}")
    if loud_heads:
        print("     句首响起点明细（前面有静音隔离即非吞音）：")
        for r in sorted(loud_heads, key=lambda r: -r["head"])[:6]:
            print(f"       idx={r['idx']:>3} t={r['t']:7.2f} head={r['head']:.2f} "
                  f"pre40={r['pre']:.4f} | {r['text']}")
    if head_cuts:
        print("     句首吞音明细：")
        for r in sorted(head_cuts, key=lambda r: -r["pre"])[:10]:
            print(f"       idx={r['idx']:>3} t={r['t']:7.2f} pre40={r['pre']:.4f} | {r['text']}")

    verdict = "BLOCK" if head_cuts else "PASS"
    print("-" * 64)
    print(f" 结论: {verdict}")
    if verdict == "BLOCK":
        print(" → 句首贴到前段音频，不得交付；按 references/04 处置。")
    print("=" * 64)
    return 2 if verdict == "BLOCK" else 0


if __name__ == "__main__":
    raise SystemExit(main())
