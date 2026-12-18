---
name: openui
description: "Use when presenting structured summaries, metrics, KPIs, comparisons, progress reports, tables, or callouts in Phoson Desktop using ```openui fenced blocks."
surfaces: desktop
---

# OpenUI in Phoson Desktop

In **Phoson Desktop**, fenced ```` ```openui ```` blocks are rendered natively with Phoson's own React components. Use them when a visual layout communicates better than plain Markdown (status summaries, KPI dashboards, comparisons, progress tracking, key-value specs, notices). For short or conversational answers, stick to normal Markdown.

## Rules

- Always use straight double quotes (`"..."`), never curly quotes (`“...”`).
- Arguments are **positional** and must match the exact order listed below.
- Define `root` as the top-level statement.
- Keep it compact: prefer a few clear cards over deeply nested containers.

## Available Components

- `Stack(direction, gap, children)`
  - `direction`: `"col"` | `"row"` (optional)
  - `gap`: `"sm"` | `"md"` | `"lg"` (optional)
  - `children`: array of child nodes
- `Card(title, children)`
  - `title`: string (optional)
  - `children`: array of child nodes
- `Text(text, variant)`
  - `text`: string
  - `variant`: `"body"` | `"muted"` | `"heading"` | `"metric"` (optional)
- `Notice(kind, message)`
  - `kind`: `"info"` | `"warn"` | `"error"` (optional)
  - `message`: string
- `KeyValue(items)`
  - `items`: array of `{ key: string, value: string }`
- `Progress(label, percent, detail)`
  - `label`: string
  - `percent`: number (0–100)
  - `detail`: string (optional)
- `Table(columns, rows)`
  - `columns`: array of header strings
  - `rows`: array of arrays of strings

## Example

```openui
root = Stack("col", "md", [header, kpis, comparison, alert])
header = Card("Release Summary", [Text("Build status for v0.1.0", "muted")])
kpis = Stack("row", "sm", [k1, k2])
k1 = Card("Tests", [Text("128", "metric"), Text("Passing", "muted")])
k2 = Card("Quality", [Progress("Coverage", 87, "target: 90%")])
comparison = Card("Components", [Table(["Module", "Status"], [["Frontend", "Ready"], ["Bridge", "Pending"]])])
alert = Notice("info", "Rendered natively with OpenUI Lang.")
```
