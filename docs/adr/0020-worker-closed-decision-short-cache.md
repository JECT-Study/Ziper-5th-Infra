# 0020 Worker isolate의 `CLOSED` 라우팅 결정 단기(5초) 캐시 도입

- 상태: 채택 — `Deploy edge manually` 배포 후 `Server-Timing`(`do-cache;desc=hit`, `do;dur=0`)으로 실환경 검증
- 날짜: 2026-12-05
- 관계: [ADR 0001](0001-home-circuit-breaker.md)의 "초기 구현에서 PoP별 상태 캐시 제외" 결정을 부분 개정하고, [ADR 0019](0019-home-circuit-do-v2-apac-ne.md)의 `ziper-home-v2`(`apac-ne`) 위에 단기 읽기 캐시를 추가한다. 회로의 권위 상태는 여전히 DO SQLite에만 저장한다.

## 배경

[ADR 0019](0019-home-circuit-do-v2-apac-ne.md)로 `ziper-home-v2`(`locationHint: "apac-ne"`)를 배포한 뒤 `https://api.ziper.cc/livez`를 실측한 결과, Warm HTTP/2 RTT는 `343–396ms`에서 `217–223ms`로 개선되었다. 그러나 `Server-Timing` 분해 결과 매 요청마다 여전히 `do;dur=61–63ms`(콜드 연결 시 `346–361ms`)의 Worker(HKG PoP) ↔ DO(`apac-ne`) 직렬 RPC 지연이 발생했다.

현재 서킷 브레이커의 헬스체크 주기는 60초, 장애 감지 목표는 최대 6분 5초(전체 전환 예산 600초)다. 모든 정상(`CLOSED`) 요청마다 매번 DO RPC를 직렬 대기하는 비용에 비해, 짧은 TTL(5초) 캐시가 도입하는 최대 반영 지연은 전체 전환 예산의 1% 미만이다.

## 결정

- `POLICY.homeDecisionCacheTtlMs = 5_000`(5초)를 도입하고, `src/index.ts`의 Worker isolate 메모리에 **`CLOSED`(`target: "home"`) 결정만** 단기 캐시한다.
  - 캐시 키는 `{ homeOrigin, expiresAt }`이며, 만료 시각은 `doStartedAt + POLICY.homeDecisionCacheTtlMs`로 계산해 DO 응답 자체가 지연되어도 최대 노후도가 5초를 넘지 않게 제한한다.
  - `OPEN`, `HALF_OPEN`, `unavailable`, `backup`(Cloud Run OIDC 토큰 포함)은 절대 캐시하지 않고 캐시를 즉시 비운다.
  - `SCHEDULE_ENABLED === "true"`이고 `scheduledBackup(now)`가 참인 예약 백업 구간에는 TTL이 남아 있어도 캐시를 우회해 즉시 DO에 질의한다.
  - `/_ops/circuit` 운영 조회는 캐시를 사용하지 않고 항상 DO `snapshot()`을 직접 읽는다.
  - 프록시 처리 중 예외(`catch`)가 발생하면 캐시를 즉시 무효화해 다음 요청이 DO를 재조회하도록 한다. (단, 사용자 요청 실패를 헬스 표본으로 합산하거나 다른 origin으로 재전송하지는 않는다.)
  - Cloudflare Workers 런타임 제약을 준수해 I/O Promise는 공유하지 않고 순수 값(`homeOrigin`, `expiresAt`)만 보관한다.
- `Server-Timing` 응답 헤더를 `do;dur=<ms>, origin;dur=<ms>, do-cache;desc=<hit|miss>`로 확장해 캐시 적중 여부와 DO RPC 절감 효과를 비밀 노출 없이 계측한다.

## 대안

- **캐시 미도입 유지:** 모든 정상 요청마다 `do;dur=61–63ms`(콜드 시 `~350ms`)가 고정 누적되며 DO 무료 요청 한도도 매 사용자 요청마다 소모된다.
- **30~60초 장기 캐시:** `CLOSED → OPEN` 전환 반영이 최대 1분까지 지연되어 장애 시 홈으로 향하는 실패 요청 기간이 불필요하게 길어진다.
- **DO의 `OPEN` 상태나 OIDC 토큰까지 Worker에 캐시:** 복구 전환(`HALF_OPEN → CLOSED`)과 토큰 수명·갱신 경합의 단일 권위(DO SQLite)를 깨뜨리므로 제외한다.

## 영향과 한계

- 같은 Worker isolate로 5초 이내에 유입되는 연속 요청의 `do;dur`를 `0ms`로 줄이고 DO RPC 호출량도 절감한다.
- 트레이드오프: DO가 `CLOSED → OPEN`으로 전환한 직후, 이미 `CLOSED`를 캐시한 기존 Worker isolate는 최대 5초간 홈 origin으로 요청을 전달할 수 있다.
- Worker isolate가 새로 기동하거나 요청 간격이 5초를 초과하는 첫 요청은 캐시 미스(`do-cache;desc=miss`)로 DO RPC를 1회 수행한다.
- 로컬 Vitest 검증은 TTL 내 캐시 히트, 만료 후 `OPEN` 반영, `/_ops/circuit` 우회, 예약 백업 경계 우회, 예외 시 무효화를 검증하며, 실제 Cloudflare PoP isolate 재사용률과 `do;dur=0` 단축은 운영 배포 후 `Server-Timing`으로 확인한다.
