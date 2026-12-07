# 0022 Cloudflare Free 한국 해외 우회 완화를 위한 임시 도쿄 Cloud Run 릴레이 및 웜업 크론 도입

- 상태 — 채택 (**임시 완화 패치** — 추후 근본 원인 해결 및 본 릴레이 제거로 구조 단순화 예정)
- 날짜 — 2026-12-07
- 관계 — [ADR 0008](0008-private-cloud-run-and-production-e2e.md)의 `ziper-production` Cloud Run 월 1,000원 상한과 격리하며, [ADR 0017](0017-custom-hostname-edge-routing.md)·[ADR 0021](0021-worker-placement-near-seoul.md)의 앞단 경로를 보완한다.

## 배경

[ADR 0021](0021-worker-placement-near-seoul.md)로 `ziper-edge` Worker를 서울(`remote-ICN`)에 배치하고, `ziper-production` Cloudflare Tunnel 역시 서울(`icn05/06/07`)에 직결되어 `/livez` 기준 Worker ↔ 홈서버 구간은 `14ms`까지 줄어들었다.

그러나 `joonamin.dev`가 Cloudflare `Free Website` 플랜이므로, `api.ziper.cc` → `api-ziper.joonamin.dev`에 배정된 Free 공유 Anycast IP(`104.21.31.216`, `172.67.179.254`)가 한국 KT 국제관문(Hop 6→7)에서 미국 서부(`LAX`/`SEA`, `138–175ms`)로 우회되었다. 결과적으로 요청마다 `한국 → 미국(LAX/SEA) → 서울(ICN) → 홈서버 → 서울(ICN) → 미국(LAX/SEA) → 한국` 태평양 U턴이 발생해 `SEA` 유입 시 `/livez` `767.5ms`, 닉네임 조회 웜 `1,048.4ms`, 신규 TCP+TLS `1,722.4ms`까지 지연되었다.

2026-12-07 격리 프로젝트(`ziper-edge-relay`, `asia-northeast1`)에서 비공개 검증 프록시로 동일 KT 회선 23건 대조 실측을 수행한 결과:
- 직접 연결(`api.ziper.cc`): 23/23건 모두 `CF-Ray: SEA`
- 도쿄 Cloud Run 릴레이 경유: **23/23건 모두 `CF-Ray: NRT` · `CF-Placement: remote-ICN`**
- E2E 중앙값: `/livez` **`767.5ms → 151.4ms`(-80%)**, `/readyz` **`526.4ms → 193.6ms`(-63%)**, 닉네임 조회 웜 **`1,048.4ms → 321.7ms`(-69%)**, 닉네임 조회 신규 연결 **`1,722.4ms → 390.6ms`(-77%)**, Go 릴레이 자체 콜드스타트 **`~61ms`**.

## 결정

1. **별도 GCP 프로젝트(`ziper-edge-relay`)로 완전 격리한다.**  
   기존 `ziper-production` 프로젝트 전체의 Cloud Run에는 월 KRW 1,000 Native Spend Cap이 걸려 있다([ADR 0008](0008-private-cloud-run-and-production-e2e.md)). 릴레이를 같은 프로젝트에 두면 릴레이 Egress가 1,000원을 초과할 때 `ziper-backup`(03:00–06:00 예약 백업 및 홈 장애 전환)까지 함께 중단될 위험이 있으므로 별도 프로젝트로 분리한다.
2. **도쿄(`asia-northeast1`, Tier 1) Cloud Run에 초경량 Go 리버스 프록시(`relay/`)를 배포한다.**  
   - `min-instances=0`, `max-instances=2`, `1 vCPU / 256MiB`, `--no-cpu-boost`, 전용 최소 권한 런타임 서비스 계정(`ziper-relay-runtime`)으로 비용·남용 상한을 고정한다.
   - 기존 `api-ziper.joonamin.dev`(`ziper-edge` Worker + DO + Tunnel + 비공개 Cloud Run 백업) 경로와 코드는 그대로 유지하고, `api.ziper.cc` CNAME을 `ghs.googlehosted.com`(Cloud Run 내장 커스텀 도메인)으로 연결해 앞단 릴레이로만 사용한다.
   - 요청 메서드·본문(1MiB+ 바이너리 멀티파트 포함)·`Authorization` JWT·`Cookie`/`Set-Cookie`·`X-Refresh-Token-Mode`·`Origin`·`If-None-Match`·`ETag`·`X-Request-Id`·`sentry-trace`·`baggage`·3xx 리다이렉트를 그대로 전달하며, 실패한 쓰기를 재전송하거나 요청 헤더·본문·토큰을 로그에 남기지 않는다.
   - `api-ziper.joonamin.dev`의 DNS가 반환하는 복수 Cloudflare IP 중 일부가 도쿄에서도 시애틀(`SEA`)로 라우팅되는 현상을 피하기 위해, IP를 하드코딩하지 않고 DNS 응답 IP들을 병렬 Dial해 가장 빠른 엣지(`NRT`)를 선택한다.
3. **콜드스타트 완화를 위해 Cloud Scheduler 5분 웜업 크론(`ziper-relay-warmup`)을 함께 운영한다.**  
   - `asia-northeast1` Cloud Scheduler(`*/5 * * * *`, `Asia/Seoul`, 재시도 `0`, 월 3개 Job 무료 한도 내)가 **업스트림(Cloudflare·DO·홈서버)을 호출하지 않는 릴레이 로컬 `/_relay/healthz`만** 호출한다.
   - `min-instances=1` 고정비(`~$2.46+/월`) 없이 추가 비용 `$0`으로 대부분의 유휴 콜드스타트를 완화한다.
4. **클라이언트 IP 뭉개짐 방지 장치를 릴레이에 내장한다.**  
   - 릴레이 도입 시 Cloudflare가 보는 `CF-Connecting-IP`가 릴레이 IP로 단일화되므로, 클라이언트가 보낸 스푸핑 헤더를 제거한 뒤 Google Front End가 덧붙인 최우측 `X-Forwarded-For` IP를 선택적 커스텀 헤더(`RELAY_CLIENT_IP_HEADER`)와 공유 비밀(`X-Ziper-Edge-Secret`, 최소 32바이트)로 전달할 수 있도록 구현한다.

## 대안

- **Cloudflare Pro($25/월) · Business($250/월) 업그레이드:** 한국(특히 KT)에서 `ICN`/`NRT` 고정을 보장하지 않아 미국(`LAX`/`SEA`) 우회가 잔존할 위험이 크고 비용 대비 효과가 낮다.
- **Cloudflare Enterprise:** 한국 `ICN` 직결이 가능하나 월 수천 달러 비용으로 소규모 프로젝트 예산에 맞지 않는다.
- **평시 DNS-Only(회색 구름) 홈 직결 + DO 자동 DNS 토글:** 완전 0원·최저 지연(`~15ms`)이지만 평시 홈서버 공인 IP 노출과 공유기 443 개방 부담이 있어 현 단계에서 보류한다.
- **신규 벤더(AWS CloudFront 등) 추가:** 무료 1TB·서울 `ICN` 직결이 가능하나 벤더 추가를 피하는 현 운영 조건에 따라 제외한다.

## 임시 패치 성격과 추후 근본 해결·제거 계획

**이 결정은 Cloudflare Free의 한국 ISP 해외 우회 문제를 덮기 위한 임시 완화 패치다.** 이 패치로 인해 다음과 같이 **원래 필요 이상의 구조적 복잡도**가 추가되었다.

- 추가 GCP 프로젝트(`ziper-edge-relay`) 및 별도 Artifact Registry·IAM·예산 관리 표면
- 추가 네트워크 홉(`한국 KT → GCP 도쿄 Cloud Run → Cloudflare NRT → 서울 Worker → 홈/백업`)과 이중 프록시 디버깅 비용
- `min-instances=0` 콜드스타트를 덮기 위한 별도 Cloud Scheduler 5분 웜업 크론
- 이중 프록시로 인한 `CF-Connecting-IP` 손실 보정(커스텀 클라이언트 IP 헤더·공유 비밀 동기화)
- Cloudflare Workers(`$0` Egress)와 달리 도쿄→한국 Egress(`$0.19/GiB`)에 따른 트래픽 비례 과금과 앞단 DDoS 노출(`max-instances=2`로 상한 제한)

따라서 **추후 본 패치로 덮어둔 근본 원인을 해결하고, 이 도쿄 릴레이와 웜업 크론을 제거해 아키텍처를 다시 단순화한다.**

### 추후 근본 해결 방향 및 제거 조건 (Exit Criteria)
1. **단일 국내/근접 진입점 통합**: Cloudflare Free 공유 IP를 사용자 정문으로 쓰지 않고도 failover·예약 전환 요구를 만족하는 단일 앞단 구조(예: 앞단 라우터·서킷 브레이커 통합, 국내 엣지 단일화, 또는 홈 직결 + 안전한 자동 전환 체계)로 전환한다.
2. **DB 구간 병목 해소 병행**: 앞단 우회 제거 후 전체 지연의 55~70%(`160–230ms`)를 차지하는 홈서버 ↔ Supabase(싱가포르) DB 왕복을 리전·커넥션 풀(`aliveBypassWindowMs`/`keepaliveTime`) 측면에서 근본 최적화한다.
3. **제거 완료 조건**: 추가 릴레이 없이 한국 회선에서 목표 응답 시간과 기존 600초 failover·예약 전환 계약이 운영 실측으로 확인되면, `api.ziper.cc` CNAME을 새 단일 진입점으로 전환하고 `ziper-edge-relay` 서비스·`ziper-relay-warmup` 크론·전용 프로젝트를 폐기한다.

## 영향과 한계

- Cloud Scheduler 5분 핑은 `min-instances=1`과 달리 100% 콜드스타트 제거를 보장하지 않는다(GCP 인프라 재조정 시 간헐적 ~61ms Go 콜드스타트 발생 가능).
- Cloud Run Egress는 한국향 `$0.19/GiB` 과금이므로 대용량 이미지 업로드는 가능한 한 오브젝트 스토리지 직통(서명 URL)으로 유지하고, `ziper-edge-relay` 프로젝트에 별도 예산 알림과 `--max-instances=2` 상한을 유지한다.
- `api.ziper.cc` 전환 전에는 `*.run.app`에서만 검증되며, 실제 `api.ziper.cc` 적용은 팀원의 `ziper.cc` DNS 변경(Google 도메인 검증 TXT 1줄 + `api.ziper.cc CNAME ghs.googlehosted.com`) 이후 완료된다.
