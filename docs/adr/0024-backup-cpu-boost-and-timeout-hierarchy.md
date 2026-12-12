# 0024 비공개 Cloud Run 백업 `--cpu-boost` 활성화 및 앞단 타임아웃 계층 정합화

- 상태 — 채택 (로컬 검증 완료, 운영 반영 및 실측 검증은 각 배포 경로 적용 후 확인)
- 날짜 — 2026-12-13
- 관계 — [ADR 0001](0001-home-circuit-breaker.md)의 Worker 30초 요청 제한, [ADR 0008](0008-private-cloud-run-and-production-e2e.md)의 `ziper-backup` `--no-cpu-boost`·30초 제한, [ADR 0022](0022-tokyo-cloud-run-edge-relay.md)의 도쿄 릴레이 타임아웃 설정을 부분 개정한다.

## 배경

2026-12-10~12 새벽 예약 전환 구간(03:00–06:00 KST)의 운영 Cloud Logging을 양쪽 GCP 프로젝트(`ziper-edge-relay`, `ziper-production`)의 공통 trace로 대조한 결과, 예약 라우팅 자체는 `api.ziper.cc` → 도쿄 릴레이 → `ziper-edge` Worker → 비공개 `ziper-backup`으로 정상 전달되었으나(로컬 `/_relay/healthz`·`302` 제외 15/15건 trace 1:1 일치), 앞단 타임아웃 역전과 백업 콜드 스타트 지연 때문에 공개 요청이 반복 실패했다.

- 최근 14일간 `ziper-backup`(`asia-southeast1`, `min=0`, `1 vCPU / 1GiB`, `--no-cpu-boost`)의 콜드 스타트 19/19건이 모두 **30.47–50.83초** 걸렸다(2026-12-12 기준 세 차례 기동 모두 `40.77–41.05초`).
- 반면 요청 경로의 타임아웃은 `Relay Go ResponseHeaderTimeout(25s) < Relay Cloud Run(30s) = Worker(30s) = Backup Cloud Run(30s) < Backup Cold Start(31–51s)`로 완전히 역전되어 있었다.
- 그 결과 2026-12-11~12 03:00–06:00 KST의 릴레이 요청 12/12건이 모두 정확히 `25.00–25.04초`에 `HTTP 502`(`relay_upstream_unavailable`)로 끊겼으며, 백업에서는 동일 요청이 기동 완료 후 정상 응답(`OPTIONS 200` 3건, 무인증 봇 `GET 401` 9건)을 완료했다. 릴레이가 30초보다 짧은 25초에 먼저 자르면서, 1차 요청 이후 16초 뒤 재시도한 `OPTIONS`까지 백업 응답 직전(~30ms 차)에 `502`로 실패했다.

## 결정

1. **`ziper-backup`에 Startup CPU Boost를 활성화하고 서비스 요청 타임아웃을 45초로 정렬한다.**
   - `scripts/deploy-cloud-run.py`에서 `--no-cpu-boost`를 `--cpu-boost`로, `--timeout=30`을 `--timeout=45`로 변경하고, `revision_matches`가 `run.googleapis.com/startup-cpu-boost == 'true'` 및 `timeoutSeconds == 45`를 강제하도록 갱신한다.
   - 기존 비용·보안 경계(`min=0`, `max=1`, `--cpu-throttling` 요청 기반 과금, `1 vCPU / 1GiB`, 비공개 IAM, 월 KRW 1,000 Native Spend Cap, `APP_STORAGE_WORKERENABLED=false`)는 그대로 유지한다.
2. **앞단 타임아웃 계층의 역전을 해소한다.**
   - `Backup Cold Start < Worker(45s) < Relay ResponseHeaderTimeout(50s) < Relay Cloud Run timeout(60s)` 순서가 유지되도록 각 계층의 상한을 정렬한다.
   - `src/policy.ts`: `POLICY.requestTimeoutMs`를 `30_000` → `45_000`(45초)로 상향한다.
   - `relay/main.go`: `defaultTransport().ResponseHeaderTimeout`을 `25s` → `50s`로 상향한다.
   - `scripts/deploy-tokyo-relay.py`: `ziper-edge-relay`의 Cloud Run `--timeout`을 `30` → `60`으로 상향한다. (`ziper-edge-relay` 자체의 `--no-cpu-boost`와 5분 로컬 `/_relay/healthz` 웜업 크론은 Go 콜드 스타트가 ~61ms이므로 유지한다.)
3. **비재전송 원칙은 유지한다.**
   - Worker와 Relay 모두 콜드 스타트 실패나 연결 중단을 숨기기 위한 자동 재시도·교차 오리진 재전송을 추가하지 않는다.

## 대안

- **도쿄 릴레이 타임아웃만 상향**: Worker(`30s`)와 백업 콜드 스타트(`31–51s`)가 그대로 남아 첫 요청이 `HTTP 503`으로 계속 실패하므로 제외한다.
- **`ziper-backup` `min-instances=1` 상시 유지**: `ziper-production`의 월 KRW 1,000 Native Spend Cap을 초과하므로 제외한다.
- **03:00–06:00 KST 백업 웜업 크론 즉시 도입**: 비공개 Cloud Run 호출용 별도 스케줄러·IAM 경계와 ADR 0001(예열 제외) 개정이 필요하므로, 먼저 `--cpu-boost`와 타임아웃 계층 정합화의 운영 실측 결과를 확인한 뒤 필요 시 별도 검토한다.
- **Worker/Relay 자동 재시도**: 결과가 불명확한 쓰기를 중복 실행할 수 있어 비재전송 정책에 위배되므로 제외한다.

## 영향과 한계

- **운영 반영 절차**: 이 PR을 `main`에 병합하고 `main` push CI가 통과해도 운영 리소스는 자동 갱신되지 않는다. 아래 세 배포를 각각 수동 실행해야 전체 적용이 완료된다.
  1. `ziper-edge` Worker: `Deploy edge manually` (`deploy-edge.yml`)
  2. `ziper-edge-relay`: `Deploy Tokyo edge relay manually` (`deploy-tokyo-relay.yml`)
  3. `ziper-backup`: `Ziper-5th-Server`의 `deploy-production.yml` Infra pin SHA를 이 PR이 병합된 `main` SHA로 갱신해 새 `sourceSha`로 쌍 배포 (`deploy-cloud-run.py`의 불변 revision 검증 때문에 기존 `sourceSha` 재사용은 거부됨)
- **비용 검증 필요**: `--cpu-boost`는 인스턴스 기동 중과 기동 직후 10초 동안 2 vCPU로 과금한다. 기동 시간 단축으로 총 vCPU-초 증가 폭이 상쇄될 것으로 예상되나, 실제 단축 시간과 월 KRW 1,000 Spend Cap 추이는 운영 반영 후 03:00–06:00 KST 자연 관측으로 확인해야 한다.
- **남은 한계**: 프런트엔드/모바일 클라이언트의 개별 HTTP 타임아웃, `ziper-backup` `startupProbe`의 5초 주기 대기(최대 5초), 애플리케이션 자체 부팅 시간(AppCDS 등) 및 무인증 스캔 봇 유입은 이 결정의 범위 밖이며 필요 시 후속 과제로 다룬다.
