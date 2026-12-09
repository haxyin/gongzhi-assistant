/** ⏸️ **挂起中**（2026-10-07）：「人工修改率」的展示组件。
 *
 * ## 为什么它在这儿，而不在 `Lesson.tsx` 里
 *
 * 用户拍板：**这个数超不超过 20%，对项目都没有实际影响**——老师自己心里有数
 * 就行，没必要在页面上摆一个数字。所以**只摘界面，底下全留着**：
 * 后端照旧每次列表都把 `edit_stats` 算好塞进响应（`web/backend/lesson.py`），
 * 定义在 `contracts/lesson.py`，测试一条没动。
 *
 * ⚠️ 因为**这个目录不在 git 下**，删掉就是真没了。所以照仓库的既定做法
 *    **归档不删**——同 `contracts/_legacy_behavior.py`、
 *    `interfaces/_legacy_classroom_analyzer.py`。
 *
 * ## 怎么恢复（五步）
 *
 * 1. 在 `Lesson.tsx` 的 import 块里加上 `EditStatsBar`
 * 2. 在 `CoverageBar` 那行下面加回渲染（`Lesson.tsx` 里原位置留了注释指路）
 * 3. 把 `tests/test_frontend_contract_drift.py` 里两条
 *    「页面**不许**渲染它」的守卫**翻回去**（那两条就是为这次挂起加的）
 * 4. `课程教案-原理与使用说明.md` §3.6 现在写的是「算了但不显示」，改回「显示在周次表上方」
 * 5. `web/verify-m2.sh` 的 E 段断言一直有效（后端没动），不用改
 *
 * ## ★ 恢复时最不能丢的一条
 *
 * `weeks_reviewed === 0`（「还没审过任何一周」）时**只说话、不给百分比**。
 * 它和「审了 10 周、10 周都没改」（一次通过，是**好消息**）是**两件完全不同的事**。
 * 把没样本画成一个漂亮的「0% ✓ 达标」，就是拿一个不存在的数字去汇报。
 * 后端在分母为 0 时给的就是 `null`，这里**不许** `?? 0` 把它兜回去。
 */

import { Alert, Space, Typography } from 'antd'

import type { EditStats } from '../api'

/** PRD 6.1 的「教案人工修改率」。
 *
 * ★★ `weeks_reviewed === 0` 时**只说话、不给百分比**。
 *   这是整块组件唯一一件不能做错的事：「还没审过任何一周」和
 *   「审了 10 周、10 周都没改」是**两件完全不同的事**——后者是「一次通过」
 *   的好消息，前者是**没有样本**。把没样本画成一个漂亮的绿色「0% ✓ 达标」，
 *   就是拿一个不存在的数字去汇报。
 *
 *   所以后端在分母为 0 时给的就是 `null`（见 `contracts/lesson.py` 的
 *   `EditStats`），这里**不许** `?? 0` 把它兜回去。
 */
export function EditStatsBar({ stats }: { stats: EditStats }) {
  const pct = (v: number) => `${Math.round(v * 100)}%`

  if (stats.weeks_reviewed === 0) {
    return (
      <Alert
        type="info"
        style={{ marginBottom: 12 }}
        message={
          <span>
            已生成 <strong>{stats.weeks_generated}</strong> 周教案，
            <strong>还没有审过任何一周</strong>
            ——修改率暂时没有样本。审过之后这里才会出数。
          </span>
        }
      />
    )
  }

  return (
    <Alert
      type="info"
      style={{ marginBottom: 12 }}
      message={
        <Space size={16} wrap>
          <span>
            已审阅 <strong>{stats.weeks_reviewed}</strong> / 已生成{' '}
            {stats.weeks_generated} 周
          </span>
          <span>
            其中 <strong>{stats.weeks_changed}</strong> 周改动过
          </span>
          <span>
            人工修改率{' '}
            {/* ⚠️ 不写 `?? 0`：真拿到 null 宁可显示一个破折号，
                也不能显示 0%。这个分支里它按构造不该为 null，
                但类型上必须处理，顺手也就把这条纪律钉死了。 */}
            <strong>{stats.edit_rate === null ? '—' : pct(stats.edit_rate)}</strong>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {' '}
              （目标 ≤20%）
            </Typography.Text>
          </span>
          {stats.avg_change !== null && (
            <span>
              平均改动 <strong>{pct(stats.avg_change)}</strong>
            </span>
          )}
        </Space>
      }
      description={
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          「改过」= 内容与模型原稿不完全一样（改一个错别字也算）。打开看过、没改就保存的周
          算「一次通过」，不计入修改率。重新生成某一周之后，这一周会回到「未审阅」。
          修改率只在**审过的那些周**上成立——审阅覆盖率低时它还不是验收结论。
        </Typography.Text>
      }
    />
  )
}
