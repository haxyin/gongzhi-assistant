/**
 * 「这个任务等了多久」的三个小工具。教案页和侧边栏任务队列面板共用。
 *
 * ★ 从 `pages/Lesson.tsx` 抽出来的（2026-10-07）。它原来是那一个文件里的私有
 * 函数，面板要用同一套算法——抄一份的话，两份对「解析不出来」的处理迟早会分岔，
 * 而分岔的症状是某个地方显示出 `NaN%` 或者一个负数。
 */

import { useEffect, useState } from 'react'

/** 一个任务从入队到现在等了多久（秒）。
 *
 * ★ `created_at`/`uploaded_at` 是后端给的**带时区的** UTC ISO
 * （`edge/store.py::_iso` 写的是 `+00:00`，pydantic 的 json 模式可能写成 `Z`）
 * ——两种 `Date.parse` 都认。
 * ⚠️ 解析不出来时返回 0 而不是 NaN：`NaN` 会一路漏进 `Progress` 的 percent，
 * 页面上显示的是「NaN%」，比不显示更糟。
 */
export function elapsedSeconds(iso: string): number {
  const t = Date.parse(iso)
  return Number.isNaN(t) ? 0 : Math.max(0, Math.round((Date.now() - t) / 1000))
}

/** 把秒数说成人话。面板与教案页用的是同一套说法。 */
export function humanSeconds(s: number): string {
  return s < 60 ? `${s} 秒` : `${Math.floor(s / 60)} 分 ${s % 60} 秒`
}

/**
 * 每秒重渲染一次，只为让「已等 N 秒」这个数字会动。
 *
 * ★ 只在**真有任务在跑**时开：空转的页面不该每秒重渲染一张表，
 *   侧边栏那块面板更不该在整个应用的生命周期里一直空转。
 * 用 1 秒而不是轮询的 4 秒，是因为秒数看起来要像活的——老师盯着一个
 * 半天不动的数字，第一反应是「卡死了」，然后就去点第二次。
 */
export function useTick(active: boolean) {
  const [, bump] = useState(0)
  useEffect(() => {
    if (!active) return undefined
    const t = setInterval(() => bump((n) => n + 1), 1000)
    return () => clearInterval(t)
  }, [active])
}
