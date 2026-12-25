# MacBook 開發接手｜2026-12-11｜6r

接續研究請讀 [研究歷程、對位與差分實測及驗收順序](RESEARCH_HANDOFF_20261211.md)。程式基準為 acc4d9b。

先讀 START-HERE.md、AGENTS.md、docs/TESTING.md。全域團隊規範若未同步，依 AGENTS.md 回報。用 python3 run_tests.py 執行合成測試。私人站台依 docs/STATION_HANDOFF.md 隔離還原，依 Lean 文件在新目錄執行檔案核對，退出碼 0 且 status passed 後才做檢測。Git 不含私人模型、金鑰、實測圖、人工答案或 workspace 離線程式及結果。

## 當前工作

本次保存 5R 的 A1 人工建議、試用統計、效能紀錄與測試。A1 保留開關，不升正式警報。正式雙圖 DINO 保留。離線方向為對位、差分、辨識螺絲、同位置 GS 核對新增。先聚焦對位與差分，暫緩 YOLO，不重跑整批。

1. 查 detector.py 的 register、refine、machine_mask、proposals 及 experiments/dino/new_model_run.py 的補提。全圖對位後九宮格微調，亮度補償後主差分 7×7、補救 3×3，預設門檻 0.13。
2. Windows 歷史紀錄中 14 張共 105 顆新增、7 顆既有。新增的 60 顆有完整候選框覆蓋、44 顆部分、1 顆無交集。混合舊流程，部分框含外擴，不能當召回率。10 張 MPT11 舊候選用錯 GS，正確為同機種 OK/0.png，正確配對的對位與差分尚待驗收。
3. 2853 的機身遮罩擋掉 207 個主差分像素。離線保留原候選，另用略過末段 11×11 侵蝕的主機凸包補提，179→183，漏點僅部分覆蓋。未改正式遮罩。下一步以正確 GS 核對完整物件覆蓋、邊緣漏檢與正常圖新增候選負擔。
4. 使用者提供的 YOLO11l 在固定 13 個緊裁圖中，9 顆指定螺絲定位 0，兩個固定反例未報，另兩框待確認。原訓練切片尺寸未知。不可推論整批效果或接入正式警報。

Windows 本機續查 workspace 下的 data-contract-integrated-20261211、yolo-candidate-replacement-20261211、yolo-local-validation-20261211、user-yolo-onnx-20261211。舊 Lean 包不能代表包含這些後續資料。缺件時只做不依賴私人資料的程式與合成測試。
