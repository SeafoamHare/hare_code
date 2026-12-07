<!--
標題格式（Conventional Commits）：<type>: <祈使句、小寫開頭、不加句號>
  type：feat / fix / refactor / test / docs / chore / perf
  例：feat: add ping RPC between hare and hare-core
一個 PR 只做一件事；超過約 400 行就考慮拆開。
這些 HTML 註解在 PR 頁面上不會顯示，可以留著，也可以刪掉。
-->

## Summary

<!-- 一到三句話：這個 PR 做了什麼。讀者只看這段也要懂。 -->

## Why

<!--
為什麼需要這個改動？原本的問題、限制或需求是什麼？
diff 看得出 what，看不出 why，這段最重要。
-->

## Changes

<!-- 重點變更，依重要性排序；機械式改動（改名、搬檔）一行帶過即可。 -->

-

## Test plan

<!-- 怎麼證明它是對的？貼指令與結果；手動測試寫出步驟。 -->

- [ ] `uv run ruff check`
- [ ] `uv run mypy`
- [ ] `uv run pytest`
- [ ] 新增或修改的測試層級：unit / integration / e2e <!-- 刪掉不適用的 -->
- [ ] 手動驗證：<!-- 例：啟動 hare-core，執行 hare ping，看到 ... -->

## Reviewer notes

<!--
希望審查者特別看哪裡？有哪些取捨、不確定的地方、刻意不做的事？
哪些檔案可以快速略過？
-->

## Risk & rollback

<!--
是否改變協定、CLI 參數、設定或環境變數等對外行為？是否不相容？
出問題時怎麼回滾？沒有風險就寫「None」。
-->

## Related

<!-- Fixes #123 / Refs #456 / 相關文件或討論連結 -->