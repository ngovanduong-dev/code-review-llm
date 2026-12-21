# B-Lite Cross-Model Evaluation (`TEST_OSS_40`)

So sánh đối chứng trực diện trên cùng **40 PR OSS** của tập `TEST_80` (`PyRevBench-120` v1.1, `manifest_sha256=b6c7dd77a406...`), `context_policy=DIFF_AST_INTENT`, `verify_enabled=True`, `repeat_idx=1`, ghép cặp **1-1 Hungarian** (`line_tolerance=3`, `require_category=True`).

## 1. Điều kiện chạy

- **Gemini (`gemini-3.5-flash-lite`):** `provider=gemini`, `rpm_limit=12`, `max_retries=2`, `allow_external_llm=True`, `temperature=0.1`.
- **Resolved model counts (`B_LLM`):** `{'gemini-3.5-flash-lite': 45}`
- **Resolved model counts (`D_HYBRID`):** `{'gemini-3.5-flash-lite': 49}`
- **Qwen baseline (`qwen-3.8-27b`, `cerebras`):** Trích xuất trực tiếp từ `docs/experiments/summary.json` (`experiments_repeat1.*.slices.TEST_OSS_40`), đối chiếu khớp 100% TP/FP/FN với DB thực nghiệm gốc (read-only).

## 2. Bảng đối chứng đầy đủ (`TEST_OSS_40`)

| Mô hình & Chế độ | View | OK/Part/Fail | TP/FP/FN | P | R | F1 | FAR | FP/PR | ACTUAL Tok (In/Out) | p50 / p95 (ms) | Lỗi (429 / schema / timeout) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `qwen-3.8-27b` • `B_LLM` | End-to-End | 33/0/7 | 8/5/9 | 0.615 | 0.471 | **0.533** | 0.143 | 0.152 | 111,257/197,207 | 4000.3 / 11197.2 | prov_err:0 (429_final:0) / schema:7 / timeout:0 |
| `qwen-3.8-27b` • `B_LLM` | Completed-Only | 33/0/0 | 8/5/4 | 0.615 | 0.667 | **0.640** | 0.143 | 0.152 | 87,141/141,207 | 3684.5 / 10958.9 | - |
| `qwen-3.8-27b` • `D_HYBRID` | End-to-End | 34/6/0 | 12/6/5 | 0.667 | 0.706 | **0.686** | 0.125 | 0.150 | 120,091/215,792 | 7295.1 / 13410.1 | prov_err:0 (429_final:0) / schema:6 / timeout:0 |
| `qwen-3.8-27b` • `D_HYBRID` | Completed-Only | 34/0/0 | 10/6/4 | 0.625 | 0.714 | **0.667** | 0.143 | 0.176 | 101,035/167,792 | 6182.8 / 13884.9 | - |
| `gemini-3.5-flash-lite` • `B_LLM` | End-to-End | 40/0/0 | 2/1/15 | 0.667 | 0.118 | **0.200** | 0.000 | 0.025 | 71,794/2,661 | 3792.1 / 5833.4 | prov_err:2 (429_final:0) / schema:0 / timeout:0 |
| `gemini-3.5-flash-lite` • `B_LLM` | Completed-Only | 40/0/0 | 2/1/15 | 0.667 | 0.118 | **0.200** | 0.000 | 0.025 | 71,794/2,661 | 3792.1 / 5833.4 | - |
| `gemini-3.5-flash-lite` • `D_HYBRID` | End-to-End | 40/0/0 | 7/2/10 | 0.778 | 0.412 | **0.538** | 0.000 | 0.050 | 81,846/3,457 | 5450.5 / 10656.1 | prov_err:1 (429_final:0) / schema:0 / timeout:0 |
| `gemini-3.5-flash-lite` • `D_HYBRID` | Completed-Only | 40/0/0 | 7/2/10 | 0.778 | 0.412 | **0.538** | 0.000 | 0.050 | 81,846/3,457 | 5450.5 / 10656.1 | - |

*(Tham chiếu `A_STATIC` trên cùng `TEST_OSS_40` từ `summary.json`: `40/0/0`, `7/0/10`, `P=1.000`, `R=0.412`, `F1=0.583`, `FAR=0.000`, `FP/PR=0.000`, `p95=2432.4 ms`.)*

*(Ghi chú lỗi mạng/retry: 3 lượt `PROVIDER_ERROR` của Gemini — `B_LLM` tại `oss_029`, `oss_041` và `D_HYBRID` tại `oss_021` — đều được `RateLimitedRouter` tự động retry thành công ngay sau đó nên không có run nào `FAILED`/`PARTIAL` (`40/0/0`); `0` lỗi schema, `0` timeout.)*

## 3. Kiểm định thống kê theo cặp (PR-Clustered Bootstrap `B=2000, seed=42` & McNemar)

| Cặp so sánh | ΔF1 | 95% CI (ΔF1) | Bootstrap p | McNemar p | Method |
| --- | ---: | --- | ---: | ---: | --- |
| gemini D_HYBRID vs gemini B_LLM | 0.338 | [0.126, 0.545] | 0.0070 | 0.1250 | `exact_binomial` |
| gemini B_LLM vs qwen B_LLM | -0.333 | [-0.645, 0.011] | 0.0600 | 1.0000 | `exact_binomial` |
| gemini D_HYBRID vs qwen D_HYBRID | -0.147 | [-0.498, 0.170] | 0.3968 | 1.0000 | `exact_binomial` |
| qwen D_HYBRID vs qwen B_LLM | 0.152 | [0.019, 0.323] | 0.0420 | 0.0625 | `exact_binomial` |

## 4. Nhận xét khoa học khách quan

1. **Hiệu quả ổn định của kiến trúc lai trên cả 2 họ mô hình:** `D_HYBRID` vượt `B_LLM` có ý nghĩa thống kê (Bootstrap 2 phía) trên **cả** `gemini-3.5-flash-lite` (`ΔF1 = +0.338`, `p = 0.0070`) **và** `qwen-3.8-27b` (`ΔF1 = +0.152`, `p = 0.0420`). Trên Gemini, phân tích tĩnh sai phân + phễu kiểm chứng nâng TP từ `2` lên `7` (bắt thêm cả lỗi ngữ nghĩa `oss_055` mà `A_STATIC` bỏ lỡ) đồng thời vẫn giữ **`FAR = 0.000`**.
2. **Đánh đổi bảo thủ của mô hình gọn nhẹ không suy luận (`<think>`):** `gemini-3.5-flash-lite` chỉ sinh `2,661`–`3,457` output token/40 PR (ít hơn **~62–74×** so với `qwen-3.8-27b`: `197k`–`216k` token). Hệ quả trung thực là độ nhạy (Recall) trên PR OSS thật thấp hơn rõ rệt (`0.118` / `0.412` vs `0.471` / `0.706`), đổi lại Precision cao hơn (`0.778` vs `0.667`), **`FAR = 0.000`**, **`0` lỗi schema** (so với `6–7` ở Qwen) và **p95 nhanh hơn** (`10.66s` vs `13.41s`). Riêng ở `D_HYBRID`, khác biệt F1 giữa Gemini và Qwen (`-0.147`) chưa có ý nghĩa thống kê ở `N = 40` (`p = 0.3968`).
3. **Lý do kỹ thuật cho cấu hình triển khai mặc định `$0`:** Mặc định runtime `gemini-3.5-flash-lite` (bọc trong `FallbackProvider` tự failover sang `gemini-2.5-flash`/`groq`/`cerebras`/`openrouter`) ưu tiên **tỷ lệ hoàn thành 100% (`40/0/0`), zero schema error, zero báo động giả trên PR sạch (`FAR = 0.000`) và chi phí `$0`/độ trễ thấp**. Người dùng cần Recall tối đa cho lỗi logic sâu có thể chọn provider suy luận (như `qwen-3.8-27b` qua `cerebras`).
