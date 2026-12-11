# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Trần Hoàng Phát · MSSV: 2A202603536 · Máy đo (CPU, số lõi, OS, Python): Apple M5, 10 lõi, macOS 27.0.1 (arm64), Python 3.15.2

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

---

## Phần A: SLI, SLO và baseline

**A1. SLI đã chọn và lý do tách TTFT/TPOT:**
- **Availability SLI:** tỉ lệ request trả HTTP `200` trên tổng số request nhận tại gateway (`success_rate`), với SLO `>= 0.99` trong cửa sổ 30 ngày (`submission/slo.json`).
- **Latency SLI:** `ttft_ms` ở phân vị `p95` (`<= 800 ms`), kèm chỉ số kết hợp `good_rate` (tỉ lệ request `200` **và** có `ttft_ms <= 800 ms`).
- **Vì sao tách TTFT và TPOT:** Với giao diện streaming, **TTFT** (Time To First Token) quyết định cảm nhận "hệ thống có phản hồi ngay không", chịu ảnh hưởng trực tiếp bởi hàng đợi decode slot, circuit breaker, retry và backoff. Trong khi đó, **TPOT** (Time Per Output Token) quyết định tốc độ chữ chạy sau khi đã chiếm được slot decode và phụ thuộc tốc độ sinh của mô hình (`main-large`: ~9,6 ms/token so với `fallback-small`: ~4,9 ms/token). Tối ưu TTFT (shedding, fallback, giảm retry) và tối ưu TPOT (chọn model, batching) đi theo hai hướng khác nhau, nên gộp thành một "total latency" sẽ che lấp nguyên nhân suy giảm trải nghiệm người dùng.

**A2. p95 TTFT tự tính và so với `results/baseline.json`:**
Chạy script Python đọc toàn bộ 137 dòng log `status == 200` trong `results/baseline.requests.jsonl` và lấy phân vị theo chỉ số `sorted(xs)[int(q * len(xs))]`:
- Tự tính từ `results/baseline.requests.jsonl`: `count = 137`, `p50 = 128.7 ms`, `p95 = 220.0 ms`, `p99 = 304.7 ms`, `success_rate = 1.0`.
- Trong `results/baseline.json`: `ttft_ms.p50 = 128.7`, `ttft_ms.p95 = 220.0`, `ttft_ms.p99 = 304.7`, `success_rate = 1.0`, `meets_slo = true`.
- Hai kết quả **khớp hoàn toàn**. (Nếu tự tính bằng nội suy tuyến tính như `numpy.percentile`, giá trị có thể lệch vài phần mười ms do `vlab/gateway.py` dùng chỉ số rời rạc `min(len(s) - 1, int(q * len(s)))`).

**A3. Error budget 30 ngày:**
- Với SLO khả dụng `99%` (`budget = 1 - 0.99 = 0.01`) trong 30 ngày (`30 × 24 × 60 = 43.200` phút):
  - **Theo thời gian:** `0.01 × 43.200 = 432 phút` (7 giờ 12 phút) downtime tương đương.
  - **Theo số request ở 300 req/phút:** tổng lưu lượng 30 ngày là `300 × 43.200 = 12.960.000` request; error budget là `0.01 × 12.960.000 = 129.600` request lỗi.

---

## Phần B: Resilience dưới chaos

**B1. Bảng trước/sau theo từng hook:**

| Thay đổi | `errors`: success / p95 / amp | `outage`: success / p95 / amp | `ratelimit`: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 156.3 ms / 1.0x | 0.0 / None / 1.0x | 0.8519 / 273.1 ms / 1.0x |
| + `is_retryable` & `max_attempts=3` | 0.9855 / 158.2 ms / 1.275x | 0.0 / None / 3.0x | 0.8519 / 265.4 ms / 1.296x |
| + `backoff_delay` (full jitter + cap) | 1.0 / 218.3 ms / 1.29x | 0.0 / None / 3.0x | 0.8889 / 1066.3 ms / 1.395x |
| + `CircuitBreaker` (5 lỗi, 2s) | 1.0 / 214.3 ms / 1.29x | 0.0 / None / 0.261x | 0.8642 / 603.7 ms / 1.296x |
| + `fallback_model="fallback-small"` (`results/chaos.json`) | **1.0 / 213.6 ms / 1.29x** | **1.0 / 172.3 ms / 1.261x** | **0.9259 / 1915.6 ms / 1.667x** |

**B2. Status được retry và lý do:**
- `is_retryable` trong `submission/policy.py` chỉ retry `{429, 500, 502, 503, 504}` vì đây là lỗi tạm thời (overload, gateway timeout, rate limit ngắn hạn) có xác suất thành công khi thử lại.
- **Không retry `4xx` khác (`400`, `401`, `403`, `404`):** đây là lỗi tất định từ phía client (sai payload, sai API key, thiếu quyền). Retry `400`/`401` không bao giờ tự khỏi mà chỉ nhân tải vô ích (khuếch đại `amplification`), tốn thêm slot/băng thông và có nguy cơ làm cạn quota hoặc kích hoạt khóa key do brute-force.

**B3. Đánh đổi `retry-after` với TTFT ở `ratelimit`:**
- Trong `vlab/provider.py`, khi vượt ITPM (`15k/key` ở `chaos/ratelimit`), provider trả `429` kèm `retry-after >= 1 s`.
- Nếu không retry (`results/before/chaos.json`), `p95 TTFT = 273.1 ms` (đạt SLO độ trễ) nhưng `success_rate = 0.8519` (trượt SLO khả dụng).
- Khi retry `429` có backoff giới hạn trần `min(0.45, retry_after_s) + U(0, 0.05)` (`results/chaos.json`), `success_rate` tăng lên `0.9259`, nhưng các request phải đợi qua 1–2 lần backoff bị đẩy `p95 TTFT` lên `1915.6 ms` (vượt ngưỡng 800 ms, khiến `good_rate = 0.8025`) và `amplification = 1.667x`.
- **Lựa chọn:** Giữ trần backoff `0.45 s` để cứu tối đa request trong ngưỡng chịu đựng ngắn thay vì ngủ đủ `>= 1 s` cho mỗi lần `429`, vì chờ nguyên `retry-after` chắc chắn phá vỡ SLO TTFT 800 ms; ở production, cách giải quyết triệt để là chủ động rate-limit theo token tại gateway trước khi gọi provider.

---

## Phần C: Công bằng giữa tenant và load shedding

**C1. Cách chọn `tenant_rate_per_s`, `tenant_burst` và `max_inflight`:**
- Provider `main-large` có `S = 6` slot decode, thời gian phục vụ trung bình mỗi request `W ≈ 0.12 + 31 × 0.008 = 0.368 s`, nên thông lượng tối đa lý thuyết khoảng `6 / 0.368 ≈ 16.3 req/s`.
- Chọn `tenant_rate_per_s = 10.0` và `tenant_burst = 20`: đủ dư cho `shop` chạy tải bình thường (`5–8 req/s` Poisson trong `baseline` và `fairness` đạt `1.0` không bị rớt burst), đồng thời kìm `noisy` (spam `30 req/s`) xuống tối đa `10 req/s` sau burst đầu.
- Chọn `max_inflight = 10` (và shed sớm nếu `recent_p95_ttft_ms > 650 ms` khi `inflight >= 5`): giữ hàng đợi tối đa ~4 request sau 6 slot bận (~`4 / 16.3 ≈ 245 ms` chờ + `120 ms` TTFT), bảo đảm request được nhận vào luôn nằm trong SLO 800 ms.

**C2. Trả 503 sớm so với xếp hàng, số `shop`/`noisy` trước và sau:**
- **Trước (`results/before/fairness.json`):** Không có bucket và shedding, 30 req/s của `noisy` làm tràn hàng đợi provider; `shop` bị kẹt chung nên `p95 TTFT = 9990.4 ms`, `good_rate = 0.1111` (có `5` request `504` timeout); `noisy` chỉ đạt `good_rate = 0.0525`.
- **Sau (`results/fairness.json`):** `TokenBucket` chặn `186` request `429` của `noisy`, `should_shed` trả `503` sớm cho `14` request dư (`noisy` `good_rate = 0.3443`). Nhờ hàng đợi không phình to, `shop` đạt **`good_rate = 0.9167`** (33/36 đạt 200, 3 request bị shed 503 do trùng burst) và **`p95 TTFT = 273.2 ms`** (giảm 36 lần so với trước).

**C3. Token bucket khi có nhiều replica và bản production:**
- Nếu chạy 3 replica gateway với `TokenBucket` lưu trong RAM từng tiến trình, mỗi replica cấp phát riêng `10 req/s` → tổng hạn mức thực tế vọt lên `30 req/s`, làm vỡ bảo vệ capacity của provider.
- Bản production cần:
  1. **Redis + Lua script** (hoặc `EVALSHA`) để đọc-tính-trừ token một cách nguyên tử (atomic) trên bộ đếm dùng chung giữa mọi replica.
  2. **Giới hạn theo token (TPM/ITPM)** thay vì chỉ đếm request, vì chi phí decode tỷ lệ với số input/output token chứ không tỷ lệ với số HTTP request.

---

## Phần D: Capacity, đầu gối, Little's law

**D1. Đầu gối trước và sau, goodput theo offered (`results/before/ramp.csv` vs `results/ramp.csv`):**

| `offered_rps` | Trước: goodput / p95 TTFT / good_rate | Sau: goodput / p95 TTFT / good_rate |
|---|---|---|
| 4 | 3.5 / 156.7 ms / 1.0 | 3.5 / 153.9 ms / 1.0 |
| 8 | 6.33 / 220.7 ms / 1.0 | 6.33 / 226.2 ms / 1.0 |
| 12 | **11.83** / 445.0 ms / 1.0 | 11.33 / 429.2 ms / 0.9577 |
| 16 | 7.33 / 1348.6 ms / 0.419 | **15.17** / 418.7 ms / 0.8667 |
| 20 | 4.67 / 2166.8 ms / 0.2414 | 14.67 / 440.7 ms / 0.7586 |
| 24 | 5.5 / 3916.5 ms / 0.2276 | 14.67 / 479.4 ms / 0.6069 |
| 28 | 3.0 / 6184.3 ms / 0.1017 | **15.17** / 467.6 ms / 0.5141 |

- **Trước (`results/before/ramp_meta.json`):** Đầu gối ở `12 req/s` (`max_goodput_rps = 11.83`), `first_step_below_slo_rps = 16`. Qua đầu gối, goodput sụp xuống còn `3.0 req/s` ở bậc `28 req/s` và `p95 TTFT` vọt lên `6184.3 ms` (hiện tượng congestion collapse).
- **Sau (`results/ramp_meta.json`):** Nhờ `TokenBucket` + `should_shed`, goodput đạt đỉnh `max_goodput_rps = 15.17` và **không sụp** qua đầu gối: ở bậc `28 req/s`, goodput giữ nguyên **`15.17 req/s`** (bằng **100%** `max_goodput_rps`), `p95 TTFT` ổn định ở `467.6 ms`.

**D2. Kiểm Little's law:**
- Theo định luật Little `L = λ · W`: với `S = 6` slot của `main-large` và thời gian phục vụ trung bình mỗi request `W = 0.12 + 31 × 0.008 = 0.368 s` (khớp `total_ms ≈ 418–456 ms` trong `results/baseline.requests.jsonl`), thông lượng tối đa lý thuyết là:
  $$\lambda_{\max} = \frac{S}{W} = \frac{6}{0.368} \approx 16.30\text{ req/s}$$
- Giá trị đo thực tế `max_goodput_rps = 15.17 req/s` (`results/ramp_meta.json`) đạt ~93% giới hạn lý thuyết (chênh 7% do phân phối đến Poisson có dao động tức thời và ngưỡng `max_inflight = 10` chủ động cắt bớt trước khi bão hòa tuyệt đối).

**D3. Số replica cho 60 req/s và giả định:**
- **Giả định:** lưu lượng phân bố đều, prompt/output tương đương bài đo (`max_tokens = 32`, `W ≈ 0.368 s`), giữ tải dưới 80% công suất thực tế (`~12–15 req/s` mỗi replica) để đảm bảo `p95 TTFT <= 800 ms` và chịu lỗi N+1 khi 1 replica bảo trì.
- **Provider:** cần tối thiểu `ceil(60 / 15.17) = 4` replica; khuyến nghị **5 replica** (mỗi replica gánh `12 req/s`, nằm đúng vùng `good_rate >= 0.95` trong `ramp.csv`).
- **Gateway:** gateway chủ yếu I/O-bound nhẹ, 1 replica chịu được vài trăm req/s, nhưng cần tối thiểu **2–3 replica** chạy sau load balancer để đảm bảo HA và zero-downtime deployment.

---

## Phần E: Cảnh báo, runbook, postmortem

**E1. Ngưỡng và % budget mỗi rule (`submission/alerts.json` → `results/alerts.json`):**
Với SLO `99%` trong 30 ngày (`720` giờ):
- **`page-fast`** (`severity: page`, `long = 60m`, `short = 5m`, `burn_rate = 14.4`): tiêu `14.4 × (1 / 720) = 2,0%` error budget trong 1 giờ. Bắt `fast_burn` sau `34 phút` (`budget_consumed = 0.0466`).
- **`page-slow`** (`severity: page`, `long = 360m`, `short = 30m`, `burn_rate = 6.0`): tiêu `6.0 × (6 / 720) = 5,0%` error budget trong 6 giờ. Bắt `slow_burn` sau `273 phút` (`budget_consumed = 0.024`).
- **`ticket-chronic`** (`severity: ticket`, `long = 4320m`, `short = 360m`, `burn_rate = 1.0`): tiêu `1.0 × (72 / 720) = 10,0%` error budget trong 3 ngày. Bắt `chronic` bằng ticket sau `2200 phút` (`budget_consumed = 0.1913`), không gây page (`chronic_paged = false`).
- Cả `blip` (3 phút) và 6 spike nhiễu đều bị lọc bởi cửa sổ kép: `blip_paged = false`, `noise_pages = 0`.

**E2. Runbook cảnh báo `page-fast`:**
- **Triệu chứng:** Cảnh báo `page-fast` kích hoạt khi tỉ lệ lỗi 5m và 1h cùng vượt `14.4×` burn rate (`~14.4%` lỗi); người dùng CSKH gặp lỗi 502/503/429 hoặc TTFT vượt 800 ms.
- **Dashboard & Log cần kiểm tra:**
  - Log JSON (`results/*.requests.jsonl`): lọc theo `status != 200`, gom nhóm theo `reason` (`provider_503`, `provider_429`, `breaker_open`, `shed`, `tenant_rate_limit`), `tenant`, `model`, `fallback`, `attempts`, `ttft_ms`.
  - Span OTel (`results/*.spans.jsonl`): kiểm tra `http.response.status_code`, `gen_ai.request.model`, `gen_ai.response.model`, `app.tenant`, `app.attempts`.
- **Các bước giảm thiểu theo thứ tự:**
  1. Xác nhận phạm vi lỗi là do 1 model (`main-large`) hay toàn bộ provider (xem `reason` và tỉ lệ `fallback = true`).
  2. Nếu `main-large` lỗi cao hoặc breaker chưa kịp mở: chuyển lưu lượng sang `fallback-small` (giảm `breaker_failure_threshold` hoặc cấu hình định tuyến tạm sang `fallback-small`).
  3. Nếu thấy một tenant (`app.tenant`) gây bão hoặc `shed` tăng vọt: siết `tenant_rate_per_s` / `tenant_burst` cho tenant đó và kiểm tra `max_inflight`.
  4. Nếu `reason = provider_429`: giảm tốc độ retry hoặc tạm cắt tải batch (`batch`) để nhường ITPM cho luồng CSKH trực tiếp (`shop`, `bank`).
- **Khi nào escalate:** Sau 15 phút xử lý mà burn rate 5m chưa giảm dưới 14.4 hoặc cả `main-large` lẫn `fallback-small` đều trả 503 → escalate lên Tech Lead / liên hệ hỗ trợ provider LLM.
- **Khi nào đóng:** Burn rate cửa sổ ngắn (`5m`) và dài (`60m`) đều tụt xuống dưới ngưỡng, `success_rate >= 0.99` và `p95 TTFT <= 800 ms` ổn định ít nhất 15 phút.

**E3. Postmortem sự cố `fast_burn` (không đổ lỗi):**
- **Tóm tắt:** Vào ngày thứ 6 của chu kỳ 30 ngày (`start_min = 7800` trong `results/alerts.json`), hệ thống gặp sự cố suy giảm khả dụng nghiêm trọng với tỉ lệ lỗi `25%` kéo dài `60 phút`, kích hoạt cảnh báo `page-fast`.
- **Tác động:** Sự cố tiêu tốn **`4,66%`** (`budget_consumed = 0.0466`) tổng error budget 30 ngày chỉ trong 1 giờ; khoảng 1/4 số request CSKH trong khung giờ này thất bại hoặc phải chờ retry.
- **Timeline (từ `results/alerts.json`):**
  - `T+0m` (`min 7800`): Tỉ lệ lỗi tăng từ nền `0.1%` lên `25%`.
  - `T+34m` (`min 7834`): Cả cửa sổ dài `60m` và ngắn `5m` vượt burn rate `14.4` → `page-fast` bắn, on-call nhận thông báo.
  - `T+60m` (`min 7860`): Tỉ lệ lỗi trở về mức nền `0.1%`, hệ thống phục hồi.
- **Nguyên nhân gốc giả định:** Provider LLM chính gặp suy giảm năng lực cục bộ (trả 503 ngẫu nhiên 25%) hoặc hết slot decode dưới tải cao, trong khi cấu hình ngưỡng/chuyển mạch fallback chưa phản ứng tức thời trước khi `page-fast` nổ.
- **Điều làm tốt:** Cảnh báo multiwindow `page-fast` phát hiện chính xác sự cố thật sau 34 phút mà không tạo cảnh báo giả từ `blip` hay các spike 1 phút (`noise_pages = 0`).
- **Điều cần cải thiện:** Thời gian từ lúc sự cố bắt đầu đến lúc có người can thiệp là 34 phút; cần tự động hóa fallback nhanh hơn để không phụ thuộc hoàn toàn vào thao tác tay.
- **Action items:**
  1. **[Owner: SRE]** Giảm độ trễ chuyển mạch tự động bằng cách theo dõi tỉ lệ lỗi trượt trên gateway để bật `fallback-small` sớm hơn (hạn: tuần tới).
  2. **[Owner: Platform]** Thiết lập dashboard theo dõi `reason` và `fallback_share` theo thời gian thực kèm link trực tiếp trong payload alert `page-fast` (hạn: 2 tuần).

---

## Ghi chú dùng AI
- **Công cụ sử dụng:** Antigravity (Gemini 4 Hydrogen).
- **Mục đích sử dụng:** Hỗ trợ giải thích cấu trúc harness, gợi ý cách triển khai các hook, đối chiếu công thức burn-rate và rà soát câu chữ trong `submission/REPORT.md`.
- **Cách tự kiểm tra:** Tôi đã trực tiếp kiểm tra lại toàn bộ mã nguồn, chạy `python3 lab.py all` để sinh lại các tệp trong `results/` từ bản cấu hình cuối cùng, đối chiếu số liệu tự tính từ `results/baseline.requests.jsonl`, và chạy `python3 -m labkit` để xác nhận hợp lệ trước khi nộp.
