"""「资料里有」和「资料里没有」，能不能靠分数分开？—— 在盒子上量。

## 为什么需要这个脚本

老师反馈：**检索原文无论输什么都会出结果，还都带着相似度**。查下来是这样：

- 暴力检索**永远**返回 top-k，跟分数高低无关（`edge/index.py` 的 `search()`）；
- 前端把 `>= 0.6` 标成绿色「成功」——而实测**无关问题**的分数就在 0.566–0.704。
  等于系统在说「找到了」，实际没有。

绝对分数这条路我们量过、**是死的**：相关 0.709–0.852 vs 无关 0.566–0.704，重叠。
中文稠密检索有个 0.55–0.60 的地板，任何单一阈值都两头错。

但这个脚本量的是**另一个量**：这次查询的**最高分高出全库均值多少**。
思路是绝对分数不可比、而**相对突出度可比**——相关资料该有一个尖峰，
无关资料整条分布是平的。而这个量是**免费**的（见 `score_profile()` 的 docstring）。

## ★ 已经量过了：三个量全废（2026-09-27）

10 个相关 / 12 个无关，**三个统计量全部重叠，间隔都是负的**：

| 统计量 | 相关最低 | 无关最高 | 间隔 |
|---|---|---|---|
| 绝对分数 | 0.709 | 0.798 | −0.089 ❌ |
| 尖峰（top − 全库均值） | 0.044 | 0.136 | −0.092 ❌ |
| 标准分 z | 1.573 | 3.643 | −2.070 ❌ |

最干净的反例：**同一门课其他章节**的问题（资料里确凿没有）里，
「LL(1) 预测分析表怎么构造」拿了 **0.723**，比 4 个真有答案的问题还高。

**→ 检索结果该不该显示，换什么统计量都决定不了。** 机制是「同一门课的问题
和这门课任何一段话在向量空间里都近」（中文稠密检索的地板），不是统计量没选对。

所以**别再沿着「换个分数/统计量」这个方向试了**。真要判准，方向是加一路
**词法**信号（BM25 对「查询里的词一个都不在库里」几乎给 0 分，稠密检索做不到），
即 BM25 + RRF 混合检索——那是比这一版更大的一块。

这个脚本留着是为了**换语料后重量**（换成真实课程资料，结论会不会变），
以及那组数字本身可复查。详见 `bench/README.md`。

## 它不做的事

**不下结论、不改门控。** 它只打印一张表，让你看两组的分布有没有重叠——
和 `MIN_SIMILARITY` 那次一模一样的做法：**先量分布（看重叠不看单点），
再决定改哪一层。** 如果重叠，那「检索结果该不该显示」就得靠如实标注
（现在前端就是这么做的），而不是靠分数。

## 跑法（在盒子上）

```bash
venv/bin/python bench/bench_recall.py                    # 用内置的那对问题
venv/bin/python bench/bench_recall.py --course '<课程id>'  # 限定课程
```

⚠️ 内置的两问**不构成标定**（一问一对说明不了分布）。要真做判断，
把它们换成你自己课程的真实问题：每边至少 10 问，相关的那组必须是
**资料里确实写了答案**的，无关的那组要和课程沾点边但答案不在资料里
（「期末考试在哪个教室」这种——纯粹乱码的分数会低到没有参考价值，
区分不出「方法不行」和「问题太离谱」）。
"""

from __future__ import annotations

import argparse
import sys

APP_DIR = "/home/inspur/gongzhi"
sys.path.insert(0, APP_DIR)

from edge.index import VectorIndex          # noqa: E402
from edge.store import Store                # noqa: E402

# 和 `web/verify-m1.sh` D 段用的是同一对，方便对照。
# 前一个是资料里确实有的（编译原理的课件），后一个资料里没有。
DEFAULT_RELATED = ["词法分析的任务是什么，它和语法分析有什么区别"]
DEFAULT_UNRELATED = ["今天济南的天气怎么样，明天要不要带伞"]


def main() -> int:
    ap = argparse.ArgumentParser(description="量一量检索分数能不能分开两类问题")
    ap.add_argument("--course", default=None, help="限定课程 id（默认全库）")
    ap.add_argument("--related", action="append", default=[],
                    help="资料里**有**答案的问题，可重复")
    ap.add_argument("--unrelated", action="append", default=[],
                    help="资料里**没有**答案的问题，可重复")
    args = ap.parse_args()

    related = args.related or DEFAULT_RELATED
    unrelated = args.unrelated or DEFAULT_UNRELATED

    store = Store()
    index = VectorIndex(store)
    from edge.embedder import get_embedder

    embedder = get_embedder()

    if index.size == 0:
        print("索引是空的——先上传几份资料再来量。")
        return 1

    print(f"库里 {index.size} 块。课程过滤：{args.course or '（全库）'}\n")

    # ── 逐问打分 ──────────────────────────────────────────────────
    # `score_profile` 每次都要重算整条分数向量，问答多的时候会慢——
    # 但那是矩阵乘，几千块的库是毫秒级，不值得为它加缓存。
    rows: list[tuple[str, str, dict]] = []
    for label, questions in (("相关", related), ("无关", unrelated)):
        for q in questions:
            vec = embedder.encode_one(q)
            prof = index.score_profile(vec, course_id=args.course)
            if prof is None:
                print(f"  [{label}] 拿不到分布：{q}")
                continue
            rows.append((label, q, prof))

    if not rows:
        print("一条都没量到。")
        return 1

    print(f"{'类别':<4} {'top':>7} {'均值':>7} {'标准差':>7} {'尖峰':>7} {'z':>7}  问题")
    print("─" * 78)
    for label, q, p in rows:
        print(f"{label:<4} {p['top']:>7.3f} {p['mean']:>7.3f} {p['std']:>7.3f} "
              f"{p['lift']:>7.3f} {p['z']:>7.2f}  {q}")

    # ── 三个统计量，逐个看两组分不分得开 ──────────────────────────
    # 做法和 `web/verify-m1.sh` D 段一样：**比的是「无关的最高」和「相关的最低」**，
    # 而不是两个平均值。平均值差得开但分布重叠，一样做不了阈值。
    print()
    rel = [p for lbl, _, p in rows if lbl == "相关"]
    unrel = [p for lbl, _, p in rows if lbl == "无关"]
    if not rel or not unrel:
        print("只有一类问题，没法比。两边都要有。")
        return 0

    # ⚠️ `z` 保留在这里只是为了**看着它失败**，别拿它当候选判据。
    #    2026-09-27 第一次跑（每边一问）就很清楚：
    #        相关 z = 2.11，无关 z = 2.53 —— **无关的反而更大**。
    #    原因是无关查询整条分布很平（标准差 0.021），一点点尖峰除以很小的分母
    #    就成了大 z。**z 在奖励「平」，方向是反的。**
    #    这正是「先量分布再决定改哪一层」的价值：不量就会以为 z 更「标准化」所以更好。
    for key, name in (("top", "绝对分数"), ("lift", "尖峰（top − 均值）"),
                      ("z", "标准分 z（★ 反的，见注释）")):
        r_lo = min(p[key] for p in rel)
        u_hi = max(p[key] for p in unrel)
        gap = r_lo - u_hi
        verdict = "✅ 分得开" if gap > 0 else "❌ 重叠"
        print(f"{name:<20} 相关最低 {r_lo:>7.3f}   无关最高 {u_hi:>7.3f}   "
              f"间隔 {gap:>+7.3f}   {verdict}")

    print()
    if len(rel) < 5 or len(unrel) < 5:
        print("⚠️ 每边不到 5 问，上面的结论只能当形状看，**不构成标定**。")
    print("判据是「相关最低 > 无关最高」——中间那条缝才是能放阈值的地方。")
    print("如果三个量全重叠：检索结果该不该显示**不能靠分数决定**，")
    print("只能如实标注（前端现在就是这么做的：不下「找到了」的结论）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
