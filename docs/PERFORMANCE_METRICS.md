# 被動效能紀錄

下次正常使用 5R 檢測時自動記錄，不會為了量測額外執行推論，也不開啟工程中間圖擷取。正式候選、警報、模型、門檻及 `result.json` 欄位不變。

- 每張輸出目錄的 `performance.json`：Engine 各後處理階段、既有 detector 階段、結果寫入、Engine 自己的鎖等待，以及整體 wall time。模型數據來自 TensorCache，包含 requests、hits、misses、session_runs、session_failures、session_seconds；每張開始 clear，失敗的 session.run 也計入次數和時間。
- 批次目錄的 `performance.json` 及 `job.json.performance`：批次工作整體時間、取得外層兩把鎖的等待、報告產生、報告驗證、source freeze SHA／記錄 I/O。`rows[].performance` 是該張 Engine 紀錄；`rows[].source_freeze_performance` 獨立記錄該張 freeze 時間。原 A1 elapsed 仍不含 freeze。
- `session_seconds` 僅涵蓋真正底層 `session.run`，不含輸入雜湊與 cache 查找；cache hit 不算模型執行。這是經由此 TensorCache 的呼叫，不代表其他程序或未經此 cache 的模型工作。

整體時間包含子階段，detector 子階段也包含在 detector.detect 中；不得相加當成總時間。Engine 時間不含呼叫端已經等待的批次鎖；批次另記 batch_lock_wait。整體時間不含效能 sidecar 本身的寫入，批次總時間也不含最後一次 job.json 寫入。時間使用 perf_counter，單位秒，不是 CPU time。

未到達的階段不出現在 stages；沒有資料的 cache 或舊／非 Engine 結果是 null（未知），不是 0。可觀測且確實沒有模型呼叫才記 0。cache requests 可包括輸入雜湊前的失敗，因此不保證總是等於 hits + misses。

執行錯誤時仍嘗試寫入 status=failed 與原錯誤。效能檔採同目錄唯一暫存檔替換；寫入失敗不改原檢測結果或原例外，Engine stderr 顯示 unavailable，批次 performance_write 回報失敗原因。若作業系統中止程序，可能沒有最終紀錄，不應將既有／缺失檔當成功證據。

合成驗證：`python -B run_tests.py`。本功能沒有執行私人圖資、185 張重跑或服務重啟；實際效能需等下一次正常操作的紀錄才能分析。

本輪未重啟既有服務，因此已在執行中的程序尚未載入新紀錄功能；之後正常使用前需由既有啟動流程重新載入新版。本輪不自行啟動或重啟。若傳入 snapshot 使用其他 session，TensorCache 計數僅代表此 wrapper，不能宣稱涵蓋該 snapshot 的全部模型工作。
