# 0019 홈 서킷 브레이커 Durable Object `ziper-home-v2` 전환 및 `apac-ne` 위치 힌트 적용

- 상태: 채택 — `Deploy edge manually` 배포 후 `Server-Timing`과 Cloudflare 관측으로 실환경 검증
- 날짜: 2026-12-05
- 관계: [ADR 0001](0001-home-circuit-breaker.md)의 고정 Durable Object 이름(`ziper-home-v1`)을 `ziper-home-v2`(`locationHint: "apac-ne"`)로 대체한다. `HOME_CIRCUIT` 바인딩과 `v1` SQLite 마이그레이션 이력은 그대로 유지한다.

## 배경

[ADR 0001](0001-home-circuit-breaker.md)에 따라 Worker는 모든 공개 요청마다 단일 SQLite Durable Object(`ziper-home-v1`)에 `decide()` RPC를 호출해 라우팅 대상을 결정한다. 그러나 최초 배포 직후 `Deploy edge manually` 워크플로의 `scripts/verify-public.ts`가 미국 GitHub Actions runner에서 첫 공개 요청을 보내면서, 위치 힌트가 없던 `ziper-home-v1`은 요청 발신지 인근(미국 리전)에 고정 생성될 수 있다.

Cloudflare Durable Objects는 이미 생성된 객체 인스턴스를 제자리에서 다른 리전으로 이동하는 기능을 지원하지 않으며, `locationHint`는 객체가 최초 생성되는 첫 `get()`/`getByName()` 호출에만 평가된다. 반면 `HomeCircuit`이 보관하는 데이터는 영구 업무 데이터가 아니라 최근 10분 헬스 윈도우, 단기 Cloud Run OIDC 토큰 캐시, 최근 100건 상태 전이 이력뿐이다.

또한 Worker 참조 이름만 새 객체로 바꾸고 기존 `ziper-home-v1`의 예약 알람을 방치하면, 기존 객체가 60초마다 계속 깨어나 홈 `/readyz`를 중복 검사하고 무료 한도를 소모하게 된다.

## 결정

- 활성 홈 서킷 Durable Object 고정 이름을 `ziper-home-v2`로 전환하고, `getHomeCircuit(env)`에서 `env.HOME_CIRCUIT.getByName("ziper-home-v2", { locationHint: "apac-ne" })`를 사용해 동북아(한국·일본) 위치 힌트를 부여한다.
  - `src/index.ts`의 일반 프록시 `decide()`와 `/_ops/circuit`의 `snapshot()` 모두 `getHomeCircuit(env)`를 사용한다.
  - `wrangler.jsonc`의 `HOME_CIRCUIT` 바인딩과 `migrations`(`tag: "v1"`)는 삭제하거나 변경하지 않는다.
- 기존 `ziper-home-v1`은 `RETIRED_HOME_CIRCUIT_NAMES`로 등록해 안전하게 자동 은퇴시킨다.
  - 은퇴 ID로 인스턴스화될 때는 생성자에서 테이블 생성·알람 재예약을 건너뛴다.
  - 기존에 예약되어 있던 60초 `alarm()`이 배포 후 마지막으로 한 번 실행되면 홈 `/readyz` 프로브를 보내지 않고 `ctx.storage.deleteAlarm()`과 `ctx.storage.deleteAll()`을 호출해 스토리지와 알람을 모두 정리하고 정적 로그(`circuit_retired`)만 남긴다.
  - 은퇴 ID에 `decide()`가 직접 호출되더라도 `{ target: "unavailable" }`을 반환해 미생성 테이블 조회 오류를 방지한다.

## 대안

- **기존 `ziper-home-v1` 제자리 이동:** Cloudflare가 기존 Durable Object 인스턴스의 리전 이동을 지원하지 않아 불가능하다.
- **일반 `"apac"` 힌트 사용:** Cloudflare 런타임이 동북아 전용 `"apac-ne"`(한국·일본)와 동남아 `"apac-se"`를 구분 지원하므로, 한국 홈서버 및 주요 국내 트래픽에 더 가까운 `"apac-ne"`를 선택한다.
- **DO namespace 및 마이그레이션 삭제 후 재생성:** 저장소 정책(`AGENTS.md`)에 위배되며 운영 중 회로 메타데이터와 롤백 호환성을 깨뜨린다.
- **PoP별 단기 라우팅 캐시 즉시 도입:** OPEN 전환 반영 지연 트레이드오프가 있으므로, 먼저 `Server-Timing`(`do;dur` vs `origin;dur`) 실측과 `apac-ne` 전환 효과를 확인한 뒤 필요 시 별도 ADR로 검토한다.

## 영향과 한계

- `locationHint: "apac-ne"`는 강제 고정이 아닌 best-effort 힌트다. 실제 배치와 `do;dur` 단축 효과는 `Deploy edge manually` 실행 후 `Server-Timing` 헤더와 Cloudflare 대시보드/관측으로 확인해야 한다.
- `ziper-home-v2`는 배포 직후 초기 `CLOSED` 상태와 빈 표본 윈도우로 시작한다. 따라서 홈 origin이 정상일 때 배포해야 하며, `Deploy edge manually`의 사전 `verify-origin.ts` 검사가 이를 전제로 게이트한다.
- 이전 Worker 버전으로 롤백할 경우 `ziper-home-v1` 생성자의 `CREATE TABLE IF NOT EXISTS`와 `INSERT OR IGNORE`로 스키마가 자동 재초기화되므로 스키마 호환성 깨짐 없이 되돌릴 수 있다.
- 로컬 Vitest(`@cloudflare/vitest-plugin`) 검증은 `ziper-home-v2` 호출·`apac-ne` 인자 전달·`ziper-home-v1` 알람 자동 정리를 확인하지만, Cloudflare 글로벌 네트워크의 실제 물리 배치와 왕복 지연 감소는 운영 배포 후 측정해야 한다.
