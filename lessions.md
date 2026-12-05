---

### 2. `lessons.md`

```markdown
# lessons.md — Engineering & Operational Lessons Learned

> Nhật ký bài học kỹ thuật và vận hành rút ra từ quá trình xây dựng và kiểm thử (`@scribe` Learning Loop).

---

## L-001: Chống nhiễu vận tải hành khách trong dữ liệu Cargo hàng không (`SCS`, `NCT`)
- **Hiện tượng:** Các bài báo về cao điểm bay Tết, mở đường bay hành khách mới hoặc khuyến mãi vé 0 đồng của hãng bay thường nhắc kèm tên cảng hàng không Tân Sơn Nhất / Nội Bài, làm tăng giả tạo điểm ưu tiên cho `SCS` và `NCT`.
- **Khắc phục:** Áp dụng trọng số phạt âm (`-45` đến `-50` điểm) cho các từ khóa hành khách/khuyến mãi vé bay trong `watchlist_scoring_rules.yaml`, đồng thời khóa đơn vị đo lường `cargo_tonnage_mt` ở tầng MCP.

## L-002: Không kích hoạt `FALSIFY` dựa trên tin đồn báo chí (`Tier 4 Media`)
- **Hiện tượng:** Tin tức trên báo điện tử về chậm tiến độ đền bù đất KCN hoặc tin đồn quy định mới có thể kích hoạt cảnh báo giảm điểm mạnh nhưng chưa có văn bản pháp lý hay BCTC xác nhận.
- **Khắc phục:** Cài đặt chốt chặn cứng trong `evaluate_supertake_thesis_health()`: nếu `Source_Tier != "Tier 1 Verified"`, trạng thái xấu nhất chỉ dừng ở `WEAKEN` kèm cờ chờ đối chiếu chéo.

## L-003: Tránh trùng lặp mã giao thoa giữa các nhóm ngành (`VGC`, `GHC`)
- **Hiện tượng:** Khi mở rộng thêm 9 nhóm ngành (~98 mã), `VGC` xuất hiện ở cả nhóm *KCN & Cao su chuyển đổi* và *Hệ sinh thái Gelex*, dễ gây trùng lặp dòng trong bản tin 17:00 và tính trùng rủi ro tập trung.
- **Khắc phục:** Sử dụng thuộc tính `cross_tags` trong YAML để chấm điểm duy nhất 1 lần trên mỗi bài viết và chỉ hiển thị tham chiếu chéo.

## L-004: Kiểm soát bùng nổ độ dài bản tin khi theo dõi > 110 mã cổ phiếu
- **Hiện tượng:** Hiển thị bảng chi tiết cho toàn bộ 115 mã cổ phiếu mỗi chiều làm bản tin vượt ngưỡng đọc nhanh và tốn nhiều output token.
- **Khắc phục:** Chia 2 tầng hiển thị — luôn xuất đầy đủ Executive Block cho 17 mã cốt lõi, và áp dụng **Exception-Based Triage (`score >= 55`)** cho 9 nhóm ngành mở rộng.

## L-005: Tách biệt luồng quét xung lực 30 phút (0-token) khỏi lịch bản tin cố định
- **Hiện tượng:** Gọi LLM mỗi 30 phút để kiểm tra tin tức gây lãng phí token Vertex AI trong các khung giờ thị trường đi ngang.
- **Khắc phục:** Chạy `scripts/tier0_catalyst_radar.py` bằng Python thuần (`0` token) kết hợp Redis deduplication (`TTL 7 ngày`), chỉ gửi JSON-RPC lên A2A Server khi có tin đạt `P0 >= 80`.

## L-006: Bảo vệ ranh giới giữa tài khoản cá nhân và dữ liệu công việc ngân hàng
- **Hiện tượng:** Các agent SaaS bên thứ ba (Fyxer, Lindy) yêu cầu quyền đọc/soạn thảo hộp thư và lịch làm việc.
- **Khắc phục:** Chỉ kết nối Fyxer và Lindy vào hộp thư Gmail cá nhân phục vụ lọc bản tin tài chính/báo cáo CTCK; tuyệt đối cách ly khỏi hạ tầng và dữ liệu khách hàng doanh nghiệp tại Techcombank.

## L-007: Tránh nhãn high-cardinality trong Cloud Monitoring Log-based Metrics
- **Hiện tượng:** Đưa trường `subject` (user ID / email) làm nhãn của `google_logging_metric` sẽ làm bùng nổ số lượng time-series và chi phí giám sát trên GCP.
- **Khắc phục:** Chỉ trích xuất các nhãn có tập giá trị hữu hạn (`role`, `rate_limited`) vào metric; giữ `subject` ở mức trường dữ liệu trong `jsonPayload` của Cloud Logging để tra cứu khi có sự cố.