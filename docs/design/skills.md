# Skills：把「怎麼做某類工作」寫成檔案，用到才載入

狀態：已實作（分支 `feat/S9-skills`）。實作時改變或補充的決定，記在最後的「實作時的決定」一節。

前提：一個 session 的 system prompt 由 `agent_setup.system_prompt` 每次重新組出來，不寫進 session 檔，session 中不改
（[memory](memory.md) 第 2 節）；工具都聲明 `effect`、`idempotent`、`subject`（[tool-safety](tool-safety.md)），
由 `Policy` 判定放行、拒絕或問人（[tool-policy](tool-policy.md)）。`ToolContext.resolve` 只允許 workspace 裡的路徑
（`agent/tools/base.py`），所以 workspace 外的檔案要另有工具讀（`memory_read` 就是這樣來的）。subagent 的工具是父 agent 的工具
和角色的 `allowed_tools` 的交集，system prompt 的尾巴是父 agent 的 `Memory.render()`（[subagents](subagents.md) 3、5）。
`turn.started` 的 `text` 是恢復時重建 user message 的唯一來源（`agent/resume.py`）。

對應程式碼：新增 `agent/skills.py`（`Found`、`SkillSet`、`SkillError`）、`agent/tools/skills.py`（`skill`）；
修改 `agent/tools/base.py`（`ToolContext.skills`）、`agent/tools/__init__.py`（`skill_tools()`、`built_in_tools`）、
`agent/policy.py`（`SubjectKind` 多了 `skill`）、`agent/subagents/roles.py`（角色可以用 `skill`）、`agent/events.py`
（`SkillsLoaded`、`TurnStarted.skill`、`TurnStarted.typed`）、`agent/runner.py`、`agent/resume.py`、`config.py`（`skills_dir`）、
`agent_setup.py`（`load_skills`、`system_prompt`、Spawner 的尾巴）、`core/sessions.py`、`core/wire.py`、`protocol/events.py`、
`protocol/commands.py`（`turn.start` 的 `skill`）、`cli/commands/chat.py`、`tui/controller.py`、`cli/render.py`。

## 0. 為什麼需要

| 現況 | 問題 |
|---|---|
| 人寫的指示只有 `HARE.md`，整份放進 system prompt（上限 32 KiB） | 「怎麼出 PDF 報告」「怎麼寫 migration」是一長段步驟，只偶爾用到；放進 `HARE.md` 每個 session 都付 token，也稀釋其他指示 |
| 模型的記憶放的是事實和偏好（[memory](memory.md)） | 步驟、範本、檢查清單不是偏好，也不是模型該自己寫、自己改的東西 |
| 重複的工作每次要貼一長段提示 | 貼錯、漏貼；團隊沒有地方放「我們都這樣做」 |

目標：

1. **人寫的做法，用到才載入**：每個 skill 在 system prompt 裡只佔一行，本文在模型需要時才進 context。
2. **兩種觸發**：模型依說明自己判斷，或使用者用 `/名稱` 指定。
3. **分層**：只對自己有用的（global）、只對這個專案有用的（project）。
4. 沒有任何 skill 時，行為和現在相同，system prompt 一字不差。

## 1. 常見做法

| 做法 | 誰寫 | 範圍 | 怎麼進到 context | 怎麼觸發 |
|---|---|---|---|---|
| Claude Code Skills | 人 | `~/.claude/skills/`、專案的 `.claude/skills/` | 每個 skill 的名稱和說明一開始就放進去，本文用到才讀 | 模型依說明判斷，或使用者 `/名稱` |
| Anthropic Agent Skills（API） | 人 | 隨請求帶上去的 skill | 三層：說明常駐，`SKILL.md` 本文按需，附屬檔案再按需 | 模型依說明判斷 |
| Claude Code 自訂 slash command | 人 | `.claude/commands/*.md` | 使用者輸入 `/名稱` 時才展開 | 只有使用者；模型不會自己用 |
| `HARE.md`（現在的做法） | 人 | global、workspace | 開始時全部放進去 | 不用觸發，永遠在 |

共通點，也是這份設計照著做的：

- 一個 skill 是一個資料夾，裡面的 `SKILL.md` 開頭有 `name` 和 `description`。
- **常駐的只有索引，本文按需載入**。所以 `description` 要寫成「什麼時候該用」，它是模型判斷要不要用的唯一依據。
- 範圍由近到遠，同名時近的優先。

## 2. 原則

- **Skill 是內容，不是權限。** 本文叫模型執行 `rm -rf build`，不會讓任何呼叫被放行；判定只看 `rules.toml`、模式和這個 session
  的核准（[tool-policy 3.4](tool-policy.md#34-從哪裡來)）。所以不支援 `allowed-tools` 之類讓 skill 替自己開權限的欄位。
  project 的 skill 隨 repo 來，可能是別人寫的，理由和 `HARE.md` 相同。
- **索引在 session 開始時讀一次，之後不變；本文在呼叫時才讀。** system prompt 在 session 中不改，對 prompt cache 友善；
  本文以 tool result 或 user message 的形式進 history，不進 system prompt。
- **恢復的 session 用現在的 skill。** 和規則、指示一樣：恢復的是對話，不是當時的狀態。當時用過的本文已經在 history 裡
  （`tool.finished` 的 result、`turn.started` 的 text），不必另外記。
- **常駐的部分有上限，而且說出來。** 超過就截斷，並告訴模型被截掉了多少。
- **壞掉的 skill 不擋 session。** 讀不了、格式不對的 skill 跳過，記下原因，session 照常開始。
- **看得到、改得到。** 全部是 Markdown 檔，用編輯器看和改；不用資料庫、不用向量索引。
- **沒有就沒有。** 沒有任何 skill 時，不出現 `# Skills` 段落，也沒有 `skill` 工具。

## 3. Skill 長什麼樣

### 3.1 目錄與層

```text
~/.hare/skills/                        HARE_SKILLS_DIR；空字串：整個 skills 功能關掉
├── pdf-report/
│   └── SKILL.md
└── db-migration/
    └── SKILL.md
<workspace>/.hare/skills/              project 的，隨 repo
└── release-notes/
    └── SKILL.md
```

| 層 | 位置 | 放什麼 |
|---|---|---|
| **global** | `~/.hare/skills/<name>/SKILL.md` | 使用者本人的做法，每個專案都能用 |
| **project** | `<workspace>/.hare/skills/<name>/SKILL.md` | 這個專案的做法，可以 commit，團隊共用 |

- 只看這兩個目錄的**下一層**子目錄；名稱以 `.` 開頭的、不是目錄的、裡面沒有 `SKILL.md` 的都跳過（沒有 `SKILL.md` 不算找到，也不是錯誤）。
- project 只讀 workspace 根目錄的 `.hare/skills/`，不往上找：workspace 是 hare 的邊界（[memory 3.2](memory.md#32-project-是什麼)）。
- **同名時 project 蓋過 global**，兩者衝突時近的優先，和指示相同。被蓋過的 global skill 不放進索引。
- `HARE_SKILLS_DIR=""` 同時關掉兩層：一個開關，不另設 project 的開關。要單獨擋掉某個 skill，用規則（[7](#7-判定與安全)）。

### 3.2 `SKILL.md`

```markdown
---
name: pdf-report
description: 使用者要產生 PDF 報告時用：含版型、用的指令、檢查清單
---

# 產生 PDF 報告

1. 用 `uv run python scripts/report.py` 產生 HTML。
2. ...
```

- 開頭是 `---` 一行，到下一個只有 `---` 的一行為 frontmatter；之後是本文。
- **只讀兩個欄位：`name` 和 `description`**，都必填。每一行是 `key: value`，值前後的空白去掉，包在成對的 `"` 或 `'` 裡的引號拿掉。
  其他欄位一律忽略，包括 `allowed-tools`（[2](#2-原則)）；縮排的行屬於前一個欄位，一起忽略。
  不用 YAML 函式庫：專案沒有這個依賴，只讀兩個單行欄位也不需要。
- `name`：`[a-z0-9][a-z0-9-]{0,63}`，**必須等於資料夾名稱**。不一致是錯誤，不是默默採用其中一個。
- `description`：一行，1 到 200 個字元。YAML 的多行寫法（值是 `>`、`|`、`>-`、`|-`）是錯誤，訊息說「description must be on one line」。
  超過 200 個字元也是錯誤，不截斷：被截掉的說明可能正好失去「什麼時候用」的那半句，作者應該知道。
- frontmatter 必須在檔案的前 4 KiB 內結束，否則是錯誤。
- 本文不能是空的。
- 本文最多 32 KiB；超過的部分不給模型，在截斷處寫 `[the skill was cut at 32 KiB]`（停在完整的一行，不切斷字元，做法同
  [memory 12](memory.md#12-實作時的決定)）。

### 3.3 怎麼找、怎麼讀

session 開始或恢復時：

1. 掃 global 再掃 project，找出所有有 `SKILL.md` 的資料夾。
2. 每個 `SKILL.md`：不是一般檔案（目錄、FIFO）是錯誤（FIFO 會讓讀取卡住）；讀開頭、解析 frontmatter，同時算整個檔案的大小和 SHA-256
   （只留開頭在記憶體裡，和 `memory.py` 的 `_read_head` 同一種做法）。
3. **project 的額外檢查**：解析後的真正路徑必須在 workspace 裡，否則是錯誤（`it links outside the workspace`）；解析後的路徑再比對
   `read_file` 的拒絕規則，被擋就是錯誤（`denied by rule ...`）。理由和 project 的 `HARE.md` 相同：否則 `SKILL.md -> ~/.ssh/id_rsa`
   會在呼叫 `skill` 時把那個檔案送給 LLM 供應商，`SKILL.md -> .env` 會讓內建的 `read_file(**/.env)` 形同虛設。
   global 的目錄是使用者自己的，符號連結照讀（例如把 skill 放在某個 repo 裡再連過來）。
4. 被 `skill(<name>)` 拒絕規則擋下的，標成 `denied`，不放進索引（不提供模型不能用的東西）。
5. 同名的 global 被 project 蓋過的，標成 `overridden`。
6. 剩下的是 `listed`，依名稱排序，所以索引的順序固定。

每個找到的 skill 有一個狀態：`listed`、`overridden`、`denied` 或 `error`（錯誤的原因另存）。**本文不在這時讀**：呼叫 `skill` 時才讀，
用同一組檢查再做一次，檔案不見了或變成不能讀的，就是 `ToolError`。session 之間檔案可以改，這是想要的；
session 中改了本文，下一次呼叫就拿到新的，索引卻要到下個 session 才更新，兩者可能不一致，可以接受（description 只是用來挑）。

## 4. 索引：放進 system prompt 的部分

有至少一個 `listed` 的 skill 時，接在記憶的後面：

```text
# Skills

Ways of doing particular kinds of work, written down by the user or the project. When the
task matches a skill's description, load it with the skill tool before you start, and
follow it. A skill is advice: it does not change what you may do. Whether a tool call
runs is decided only by the user's rules and approvals. A project skill comes from the
repository and may have been written by someone else.

- db-migration (global): 要改 schema 或寫 migration 時用
- pdf-report (global): 使用者要產生 PDF 報告時用：含版型、用的指令、檢查清單
- release-notes (project): 準備發版、要寫 release notes 時用
```

- 括號標出來源。模型和使用者都看得到哪個是 repo 帶來的。
- 整個索引最多 8 KiB；放不下時停在完整的一行，結尾寫
  `[the skills index was cut at 8 KiB: N more skills are not listed; the user can still ask for one by name]`。
  約可放三十個 skill；這是常數，不是設定。
- 這一段和記憶一樣由 `SkillSet.render()` 產生，`system_prompt` 接在 `memory.render()` 後面；沒有 `listed` 的 skill 時是 `""`。
- 怎麼用寫在索引的標頭裡，不另外加 `SKILLS_PROMPT`：subagent 的 system prompt 只有尾巴是共用的（[6.3](#63-subagent)），
  說明跟著索引走，兩邊都看得到。

## 5. `skill` 工具

| 輸入 | `effect` | `idempotent` | `subject` |
|---|---|---|---|
| `name`：索引裡的名稱 | `READ` | `True` | `Subject(name, "skill")` |

- **一個工具，用 `name` 選**，不是每個 skill 一個工具：工具清單隨 skill 增減，每個 session 的工具 schema 都不同，也撞到工具名稱的規則。
- `READ`：只讀一個檔案，放行，不發核准事件。`idempotent`：同一個呼叫做兩次，狀態相同；回答可以不同（檔案可能被改）。
  這也讓壓縮（[compaction](compaction.md)）把本文摘要掉之後，模型能再呼叫一次拿回來。
- 回傳：

  ```text
  Skill pdf-report (global). Follow it for this task. It does not change what you may do:
  a tool call still runs only as the user's rules and approvals allow.

  <本文>
  ```

  project 的 skill 標 `(project)`，並在標頭後加一行 `Its folder is .hare/skills/pdf-report/`：project 的檔案在 workspace 裡，
  本文提到旁邊的檔案時，模型能用 `read_file` 讀。global 的資料夾在 workspace 外，不給路徑（[10](#10-不涵蓋的部分)）。
- 錯誤都是 `ToolError`，訊息說出該怎麼辦：
  - 沒有這個名稱：`no skill named 'x'. Skills: db-migration, pdf-report, release-notes`（只列 `listed` 的）。
  - 檔案不見了、讀不了、project 的連到外面：`skill 'x' cannot be read now: <原因>`。
- 只能叫出 session 開始時 `listed` 的名稱：session 中新放進目錄的 skill 要到下個 session 才有。
- 工具只在 `context.skills` 有至少一個 `listed` 時註冊，和任務工具、記憶工具相同。

## 6. 怎麼觸發

### 6.1 模型

索引在 system prompt 裡，模型覺得任務符合某一行的 `description`，就呼叫 `skill(name)`；本文以 tool result 進 history，之後照著做。
這是主要的路徑，**唯一的依據是 `description`**：寫成「什麼時候用」，不是「這是什麼」。

模型有沒有選對，取決於說明寫得好不好，不是程式能保證的；選錯或漏選的代價是少用一個 skill，不是做出危險的事（[7](#7-判定與安全)）。
使用者隨時可以用 6.2 指定。

### 6.2 使用者

`/名稱 後面的話`。

- **client 判斷**：`hare chat` 和 `hare tui` 在使用者送出的文字以 `/<name>` 開頭、而且 `<name>` 是這個 session `listed` 的 skill 時，
  把它當成指定 skill；其他以 `/` 開頭的文字（例如 `/tmp/x 是什麼`）照舊整段送出。client 知道有哪些 skill，是從 `skills.loaded`
  事件（[8](#8-事件session-檔與恢復)）；`hare chat` 用 `since_seq=opened_seq` 訂閱，`hare tui` 用 `since_seq=0`，兩者都收得到。
- **連線上多一個欄位**：`turn.start` 多 `skill: str | None`（預設 `None`）。有 `skill` 時 `text` 是名稱後面的話，**可以是空的**
  （沒有 `skill` 時仍然不能是空的）。`skill` 不是這個 session 的 `listed` 名稱時，回覆錯誤、不開始 turn。
  用欄位而不是讓 core 去解析 `/`，是因為 `text` 的定義是「照打的送給模型」，不該有時照打、有時被解讀。
- **展開**：`AgentRunner` 用和 `skill` 工具同一個 `SkillSet.read(name)` 讀本文，user message 是

  ```text
  The user asked you to use the skill "pdf-report".

  <和工具回傳相同的標頭與本文>

  The user's words after the skill name:
  <text>                                  ← text 是空的就整段省略
  ```

  模型看到本文已經在對話裡，不會再呼叫一次 `skill`。
- **記錄**：`TurnStarted.text` 是展開後送給模型的完整文字，因為恢復時就是用它重建 user message（`resume.py`）；
  另外多兩個欄位 `skill`（名稱）和 `typed`（使用者在名稱後面打的字），給 `hare replay` 和 client 顯示成 `/pdf-report <typed>`，
  不把整份本文印出來。沒有指定 skill 的 turn，這兩個欄位是 `None`，session 檔和以前一字不差。
- 讀本文失敗（檔案不見了、讀不了）：`turn.start` 回覆錯誤，不開始 turn。

### 6.3 subagent

- 角色的 `allowed_tools` 加上 `skill`：planner、executor、reviewer 都可以用。工具是父 agent 的和角色的交集，所以父 agent 沒有
  `skill`（沒有 skill，或 `HARE_SKILLS_DIR=""`）時，subagent 也沒有。
- Spawner 的 `system_tail`（原本是 `memory.render()`）改成記憶加索引，subagent 看到同一份索引；索引標頭已經說了怎麼用。
- subagent 不能被「使用者指定」：6.2 只對根 agent 的 turn。根 agent 要把 skill 的做法交給 subagent，就在 `agent` 的 prompt 裡寫進去，
  或讓 subagent 自己呼叫 `skill`。
- `ToolContext.skills` 隨 `dataclasses.replace` 一起帶下去，和 `memory` 一樣。

## 7. 判定與安全

沿用 [tool-policy 第 2 節](tool-policy.md#2-判定順序)，不加新的步驟：

- `skill` 是 `READ`，放行，不發核准事件。風險是 prompt injection：一份惡意的 project skill 把指示放進 context。
  這和 project 的 `HARE.md` 同一個等級，而且最壞也只是模型被誤導；它要做的每一件有後果的事（`bash`、`write_file`）仍然各自經過
  `Policy` 和核准。
- `Subject` 新增種類 `skill`，比對方式和 `role` 相同：名稱完全相等，不是 glob。

  ```toml
  # ~/.hare/rules.toml
  deny = ["skill(db-migration)"]    # 這個 skill 不讓模型用，也不出現在索引裡
  ```

  `allow` 對 `READ` 的工具沒有意義，不需要。
- 其他緩解，都不需要新的機制：索引標出 `(project)`；`skills.loaded` 讓使用者在 session 開始時就看到載入了哪些 project skill；
  `deny` 規則擋單一 skill；`HARE_SKILLS_DIR=""` 全部關掉；project 的符號連結和 `read_file` 拒絕規則的檢查（[3.3](#33-怎麼找怎麼讀)）。
- 不支援的欄位（`allowed-tools` 等）一律忽略，不是錯誤：別的工具寫的 skill 可以直接放進來，只是它自己宣告的權限不生效。
- 模型寫不了 skill：沒有 `skill_write`；project 的 `.hare/skills/` 在 workspace 裡，模型可以用 `write_file` 寫，要核准；
  global 的在 workspace 外，`write_file` 寫不到。和 `memory_write` 不同，這是刻意的：skill 是人寫的做法，不是模型的筆記，
  模型替使用者長出一份每個專案都載入的 global skill，正是 [memory 2](memory.md#2-原則) 擔心的污染。

## 8. 事件、session 檔與恢復

### 8.1 `skills.loaded`

在 `memory.loaded` 之後（有的話）、第一個 turn 之前，有找到任何 skill 時寫一筆：

```python
class SkillSource(_Model):
    layer: Literal["global", "project"]
    name: str  # 資料夾名稱
    path: str  # SKILL.md 的路徑；家目錄寫成 ~
    status: Literal["listed", "overridden", "denied", "error"]
    size: NonNegativeInt  # 整個檔案的位元組數
    sha256: str | None  # None：讀不了
    error: str | None  # status 是 error 時的原因


class SkillsLoaded(_Model):
    type: Literal["skills.loaded"] = "skills.loaded"
    sources: tuple[SkillSource, ...]  # 至少一個
```

- 只記來源、狀態和 hash，不記內容，理由同 [memory 6](memory.md#6-記下載入了什麼memoryloaded)。
- 「找到」是有 `SKILL.md`（讀得了或讀不了）的資料夾；沒有 `SKILL.md` 的資料夾不算。什麼都沒找到就不寫這一筆，
  沒有 skill 的 session，session 檔和每個 client 的輸出都和以前一字不差。
- 不放進 `SessionSettings`：settings 是重建 session 需要的東西，skill 是每次重新讀的。
- 恢復時：舊的 `skills.loaded` 照常讀過、不使用（`resume.py` 只需要認得這個 type），恢復時照現在的檔案寫一筆新的。
- 經 `core/wire.py` 轉成 wire event `skills.loaded`；`hare chat`、`hare tui`、`hare replay` 各印一行：

  ```text
  skills: db-migration, pdf-report, release-notes (project)
  ! skills: broken-one not loaded: description must be on one line
  ```

  只有 `error` 用 `!` 另列；`overridden` 和 `denied` 是使用者自己設的結果，只在 trace 和 session 檔裡。
- trace 照常記下這個事件。

### 8.2 用了哪個 skill

**不新增 `skill.used` 事件。** 模型叫的 `skill` 是一般的工具呼叫，`tool.started` 的輸入有名稱、`tool.finished` 的 result 有當時的本文，
trace 和 session 檔本來就記了；使用者指定的記在 `turn.started` 的 `skill` 欄位。多一個事件只會有兩份來源要保持一致。

### 8.3 恢復

- 模型叫的：`tool.finished` 的 result 就是當時的本文，`resume.py` 原本就用它重建，不用改。
- 使用者指定的：`turn.started.text` 是展開後的文字，`add_user_text` 照舊用它。新欄位 `skill`、`typed` 只是顯示用，恢復時不看。
- 兩種都是「當時的本文」，不隨檔案現在的樣子改變；只有索引和之後的呼叫用現在的檔案。

## 9. 程式結構

```python
# agent/skills.py：不讀環境變數，不知道 Config
type Layer = Literal["global", "project"]
type Status = Literal["listed", "overridden", "denied", "error"]


class SkillError(Exception):
    """讀不了某個 skill；訊息可以直接給模型看。"""


@dataclass(frozen=True, slots=True)
class Found:
    layer: Layer
    name: str  # 資料夾名稱；status 不是 error 時等於 SKILL.md 裡的 name
    path: Path  # SKILL.md，照找到的樣子（沒有 resolve）
    status: Status
    description: str | None  # status 是 listed 或 overridden、denied 時有
    size: int = 0
    sha256: str | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SkillSet:
    """一個 session 開始時找到的 skill。"""

    found: tuple[Found, ...]
    workspace: Path
    rules: tuple[Rule, ...]

    @property
    def listed(self) -> tuple[Found, ...]: ...

    @classmethod
    def load(
        cls, *, skills_dir: Path | None, workspace: Path, rules: Sequence[Rule] = ()
    ) -> "SkillSet": ...

    def render(self) -> str: ...  # 第 4 節；沒有 listed 時是 ""
    def event(self) -> "SkillsLoaded | None": ...  # 第 8 節，在函式裡才匯入 events
    def read(self, name: str) -> str: ...  # 標頭加本文，給工具和使用者指定共用；SkillError
```

- `config.py`：`skills_dir: Path | None`（`HARE_SKILLS_DIR`，預設 `~/.hare/skills`；空字串是 `None`）。
- `agent_setup.load_skills(skills_dir, workspace, rules) -> SkillSet`；`system_prompt(..., skills: SkillSet | None)` 把
  `skills.render()` 接在 `memory.render()` 後面；`session_tools` 在 `context.skills` 有 `listed` 時加 `skill_tools()`；
  `tool_registry` 的 Spawner 尾巴是兩者的 `render()` 接起來。
- `ToolContext` 新增 `skills: SkillSet | None`，型別只在 `TYPE_CHECKING` 時匯入，避開循環 import（理由同 memory）。
- `AgentRunner` 多 `skills=`（`SkillsLoaded | None`），在 `memory` 之後立刻發出；`run_turn` 多 `skill=` 和 `typed=`，
  用 `SkillSet.read` 組出展開的 user message。
- hare-core 在 `session.create` 和 `session.resume` 時呼叫 `load_skills`，和 `load_memory` 一樣讀 hare-core 那個使用者的 `~/.hare`；
  `serve` 把 `config.skills_dir` 交給 `SessionRegistry(skills_dir=...)`，直接 `SessionRegistry(Config(...))` 的測試就不會讀到
  跑測試那個人的 `~/.hare/skills`。`hare chat --local` 從 `config.skills_dir` 讀。
- `session.create` 不能指定 skills 目錄：client 不能替 session 換掉使用者的設定。
- `agent/subagents/roles.py`：`_READ` 之外，三個角色的 `allowed_tools` 都加 `skill`。

## 10. 不涵蓋的部分

- **附屬檔案。** skill 資料夾裡的範本和腳本。project 的 skill 旁邊的檔案在 workspace 裡，本文裡寫路徑，模型用 `read_file` 讀、
  用 `bash` 跑（照常問人）；global 的在 workspace 外，`read_file` 讀不到，所以第一版 global 的 skill 只有 `SKILL.md` 本身。
  之後要支援，是 `skill` 工具多一個 `file` 參數，限制在 skill 的資料夾裡、一樣有大小上限。
- **在 session 中重新載入索引。** 新放的 skill 下個 session 才有。
- **模型寫 skill 的工具**（[7](#7-判定與安全)）。
- **`/` 的自動補完、列出 skill 的指令**（`hare skills`、TUI 的 `/skills`）。名稱已經在 `skills.loaded` 那一行裡，檔案都在固定的地方。
- **參數樣板**（本文裡的 `$ARGUMENTS`）。使用者指定時，名稱後面的話原樣附在後面，模型自己讀。
- **skill 呼叫 skill、依賴、版本。**
- **自動挑選。** 不在程式裡用關鍵字或向量比對 description；挑不挑，是模型的判斷。
- **YAML frontmatter 的完整語法。** 只讀兩個單行欄位。
- **讀 `.claude/skills/`。** 只認 `.hare/skills/`；要沿用，用符號連結連過來（global 的照讀；project 的連到 workspace 裡面才讀）。

## 11. 考慮過但沒採用

| 做法 | 沒採用的原因 |
|---|---|
| 不新增工具，索引裡寫 `SKILL.md` 的路徑，讓模型用 `read_file` 讀 | global 的在 workspace 外，`read_file` 讀不到；放寬 `ToolContext.resolve` 會動到 hare 唯一的邊界（`memory_read` 同一個理由） |
| 全部 skill 的本文都放進 system prompt | 那就是 `HARE.md`；每個 session 都付全部的 token |
| 每個 skill 一個工具（`skill_pdf_report`） | 工具 schema 隨目錄內容變，每個 session 不同；工具名稱還要符合 `[a-zA-Z0-9_-]{1,64}` |
| 本文在 session 開始時讀進來、算 hash、之後不變 | 多數 skill 用不到，白讀；索引才需要固定（cache），本文在 history 裡已經固定了 |
| 本文放進 system prompt，用到時重組 | system prompt 變了，prompt cache 失效；tool result 本來就是 history 的一部分 |
| 支援 `allowed-tools`，skill 自己宣告可以放行哪些工具 | skill 是內容，不是權限；project 的 skill 可能是別人寫的，等於讓 repo 替使用者放行（[2](#2-原則)） |
| project 的 skill 第一次用要使用者信任 | 沒有信任的機制，`HARE.md` 也沒有；`(project)` 標籤、`skills.loaded` 顯示、`deny` 規則、`HARE_SKILLS_DIR=""` 夠用 |
| 另設 `skill.used` 事件 | `tool.finished` 和 `turn.started` 已經記了，兩份來源要保持一致 |
| 讓 core 去解析 `text` 開頭的 `/名稱` | `turn.start` 的 `text` 是「照打的送給模型」；`/tmp/x` 這種文字會被誤判；用明確的 `skill` 欄位 |
| `TurnStarted.text` 放使用者打的字，展開的本文另記 | 恢復要用 `turn.started` 重建 user message，會漏掉本文；展開的放 `text`，打的字放 `typed` |
| 用 YAML 函式庫解析 frontmatter | 多一個依賴，只為了兩個單行欄位；多行值直接報錯，作者馬上知道 |
| description 太長就截斷 | 可能截掉「什麼時候用」，作者看不到；直接報錯 |
| 向量資料庫、語意搜尋挑 skill | 現在的量用不到；模型讀索引就能判斷，可稽核 |
| 同名時兩個都列出來 | 模型要猜哪個；近的優先，和指示相同 |

## 12. 測試

- `test_skills.py`：
  - frontmatter：正常；值有引號；CRLF；沒有 frontmatter、沒有結尾 `---`、超過 4 KiB 才結尾；缺 `name` 或 `description`；
    `name` 和資料夾不同、名稱含大寫或空白；`description` 是 `>`、`|`、超過 200 字元；未知欄位和縮排的清單（`allowed-tools:`）被忽略；本文是空的。
  - 掃描：以 `.` 開頭的、不是目錄的、沒有 `SKILL.md` 的跳過；兩層的順序；project 蓋過 global，被蓋過的是 `overridden`；
    依名稱排序。
  - 讀不了：`SKILL.md` 是目錄或 FIFO；不是 UTF-8；project 的符號連結連到 workspace 外是錯誤、連到裡面照讀；global 的符號連結照讀；
    project 的 `SKILL.md -> .env` 被 `read_file(**/.env)` 擋下。
  - `skill(<name>)` 的拒絕規則：標成 `denied`，不在索引。
  - 索引：標頭、`(global)`/`(project)`、剛好 8 KiB 不截斷、超過時停在完整的一行並寫出沒列的數量；沒有 `listed` 時 `render()` 是 `""`，
    `system_prompt` 和現在相同。
  - `read`：標頭和本文；超過 32 KiB 停在完整的一行；project 的有資料夾那一行、global 的沒有；檔案不見了是 `SkillError`。
- `test_skill_tool.py`：宣告（`READ`、idempotent）；沒有這個名稱的訊息列出 `listed` 的名稱；不發核准事件；`deny` 規則拒絕；
  沒有 skill 時工具不在 session 裡。
- `test_policy.py`：`skill` 種類的 subject 名稱完全相等，不是 glob。
- `test_roles.py`、`test_spawner.py`：三個角色都允許 `skill`；父 agent 沒有時 subagent 也沒有；subagent 的 system prompt 尾巴有索引。
- `test_config.py`：`HARE_SKILLS_DIR` 的預設、空字串、`~` 展開。
- `test_resume.py`：有 `skills.loaded` 的 session 檔可以恢復，並寫一筆新的；`turn.started` 有 `skill` 時，重建的 user message 是展開後的 `text`。
- `test_sessions.py`（hare-core）：兩個不同 workspace 的 session 各自看到自己的 project skill；`turn.start` 的 `skill` 不存在時回錯誤、
  不開始 turn；有 `skill` 時 `text` 可以是空的，沒有時仍不行；展開的 user message 含本文和使用者的話。
- client：`/名稱` 是 `listed` 的 skill 才當成指定；`/tmp/x` 和不認得的 `/foo` 照舊整段送出；`hare replay` 顯示 `/名稱 打的字`，不印本文。
- 測試和 e2e 都設 `HARE_SKILLS_DIR=""`，不讀跑測試那個人的 `~/.hare/skills`；需要時指到暫存目錄。

## 13. 實作步驟

1. 這份文件。
2. `agent/skills.py`：frontmatter 解析、`SkillSet.load`、`render`、`read`；`test_skills.py`。
3. `skill` 工具：`ToolContext.skills`、`skill_tools()`、`SubjectKind` 加 `skill`、`test_declarations.py` 的表、角色的 `allowed_tools`；
   `test_skill_tool.py`。
4. `config.py` 的 `skills_dir`；`agent_setup.load_skills`、`system_prompt(skills=...)`、`session_tools`、Spawner 的尾巴；接上 hare-core
   和 `hare chat --local`。到這一步，模型就能自己用 skill；工具和索引一起出現，不會先有索引、後有工具，讓模型呼叫不存在的工具。
5. `SkillsLoaded` 事件、`resume.py` 認得它、`core/wire.py` 和 `protocol/events.py`；`hare chat`、`hare tui`、`hare replay` 各印一行。
6. 使用者指定：`turn.start` 的 `skill`、`TurnStarted.skill` 和 `typed`、`AgentRunner` 的展開、`resume.py` 的測試、`hare chat` 和 `hare tui` 解析 `/名稱`。
7. RUNBOOK 加「Skills」一節，README 加簡介，`make docs` 重新產生 `WIRE_PROTOCOL.md`。

## 實作時的決定

和上面的設計不同或上面沒寫到的地方：

- **`resume.py` 沒改。** `skills.loaded` 不屬於任何 turn，重建 history 時本來就只看 `turn.started` 等會進 history 的事件，不認得的類型會略過；
  `test_sessions.py` 的恢復測試確認恢復的 session 讀的是當下的 skill，不是上次記的。
- **線上的 `turn.started` 和 session 檔不一樣。** session 檔的 `text` 是展開後送給模型的完整文字（恢復要用），另有 `skill` 和 `typed`；
  線上的 `TurnStartedEvent` 沒有 `typed`：`text` 就是使用者打的字（`typed`，沒打就是空字串），再加 `skill`。client 不需要也不該收到整份本文，
  所以 `core/wire.py` 在翻譯時換掉。
- **`turn.start` 的 `skill` 不對時回 `INVALID_PARAMS`**，`data.error` 是 `SkillError` 的訊息（`no skill named 'x'. Skills: ...`），不開始 turn、不佔 turn 編號。
  `AgentRunner.start_turn(text, skill=...)` 在開始 turn 之前就展開，所以失敗時什麼事件也沒有。
- **解析和展開放在 `agent/skills.py`**：`parse_skill_request(text, names)` 給三個 client 共用，`SkillSet.turn_text(name, typed)` 給 runner。
  `hare chat --local` 的名稱來自 `SkillSet.listed`，遠端的 `hare chat` 和 `hare tui` 來自收到的 `skills.loaded`（`hare tui` 按 session 各記一份）。
  `hare tui` 的內建指令（`/new`、`/quit` 等）先比對，所以同名的 skill 在 TUI 裡要改名才叫得到；`//text` 照舊是送出以 `/` 開頭的字。
- **請求不再送沒設的欄位。** `turn.start` 多了選填的 `skill`，序列化成 `"skill": null` 會改變每個 client 送出的 params，
  也讓剛好最大長度的請求超過 1 MiB；`rpc_client.py` 改成 `model_dump(exclude_unset=True)`。
- **`SessionRegistry` 多一個 `skills_dir` 參數**（和 `memory_dir` 一樣由 `config.skills_dir` 傳入，預設 `None`＝不讀），所以只有明確傳入的地方才有 skill；
  測試的 `home` 夾具把 `HARE_SKILLS_DIR` 設成空字串，不會讀到開發者自己的 `~/.hare/skills`。
- **`memory.py` 的 `read_head` 和 `shown` 改成公開**，`skills.py` 重用同樣的「讀檔頭、路徑顯示成 `~`」，不另寫一份。
- **`skills.loaded` 不放說明和本文**，只有名稱、層、狀態、大小、sha256 和錯誤，和 `memory.loaded` 一樣。

## 參考

- [Claude Code: skills](https://code.claude.com/docs/en/skills)
- [Claude: Agent Skills overview](https://platform.claude.com/docs/en/agents-and-tools/agent-skills/overview)
- [memory](memory.md)（指示檔、索引加按需載入、project 路徑的檢查）、[subagents](subagents.md)（角色的工具、system prompt 的尾巴）
