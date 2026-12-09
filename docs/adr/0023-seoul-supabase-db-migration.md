# 0023 운영 PostgreSQL(Supabase) 서울(`ap-northeast-2`) 리전 이전

- 상태 — 채택 (Secret Manager 고정 버전 전환 및 쌍 배포 적용 예정)
- 날짜 — 2026-12-10
- 관계 — [ADR 0015](0015-secret-manager-single-source.md)의 Secret Manager 고정 버전 단일 원본 체계를 그대로 사용해 홈서버와 Cloud Run(`ziper-backup`)의 DB 연결을 동시에 전환한다.

## 배경

[ADR 0021](0021-worker-placement-near-seoul.md)과 앞단 도쿄 릴레이 적용 이후 앞단 네트워크 지연은 크게 줄었으나, 실제 운영 API 응답 시간의 60~80%(`600–1,020ms`)가 한국 홈서버 ↔ 싱가포르(`ap-southeast-1`) Supabase PostgreSQL 왕복(쿼리당 `~75ms` × 요청당 8~13회)에서 발생했다.

사전 점검 결과 운영 이미지 스토리지는 이미 Cloudflare R2(`STORAGE_PROVIDER=r2`)를 사용 중이며, Supabase 쪽에는 PostgreSQL `ziper` 스키마(21개 테이블, Flyway `V1`–`V17`, 약 1.3MB)와 최소 권한 롤(`ziper_migrator`, `ziper_app`)만 존재했다.

## 결정

1. **서울(`ap-northeast-2`) 리전의 신규 Supabase PostgreSQL로 `ziper` 스키마를 이전한다.**
   - 기존 싱가포르 프로젝트는 전환 완료 및 안정화 확인 전까지 삭제하거나 중단하지 않고 유지한다(Expand → Cutover → Contract).
   - 서울 DB에 `ziper_migrator`(스키마·테이블 소유 및 Flyway 전용)와 `ziper_app`(런타임 CRUD 최소 권한, `ziper.flyway_schema_history` 접근 차단)을 새 40자 랜덤 비밀번호로 생성하고, 기존 `ziper-db-ca` v1으로 `sslmode=verify-full` 접속을 검증했다.
   - 한국 회선에서 서울 Supabase Session Pooler(`port 5432`)까지의 순수 SQL 왕복(`SELECT 1`)은 `9.7–10.6ms`로 기존 싱가포르(`~75ms`) 대비 약 7.5배 단축되었다.
2. **애플리케이션 `DataSource` 코드 변경 없이 [ADR 0015](0015-secret-manager-single-source.md)의 Secret Manager 고정 버전 교체로 양쪽 origin을 동시 전환한다.**
   - `ziper-runtime-properties` 버전 `6 → 7` (`DB_JDBC_URL`·`DB_USERNAME`·`DB_PASSWORD`만 서울 Session Pooler 및 새 `ziper_app`으로 교체, 나머지 운영 키 100% 보존)
   - `ziper-home-migration-properties` 버전 `1 → 2` (`MIGRATION_JDBC_URL`·`MIGRATION_USERNAME`·`MIGRATION_PASSWORD`를 서울 Session Pooler 및 새 `ziper_migrator`로 교체)
   - `ziper-db-ca` 버전 `1` 유지 (`verify-full` 호환 확인)
   - `config/production.json`의 `secretVersions`를 `7` / `2` / `1`로 갱신한 뒤, Server caller의 Infra pin 갱신과 쌍 배포(home + `ziper-backup`)로 두 origin을 동시에 서울 DB로 전환한다.
3. **사전 정합성 검증 및 컷오버 안전장치를 유지한다.**
   - PostgreSQL 17 `pg_dump` / `psql` 복원 후 21개 테이블별 행 수(321건), 15개 시퀀스 `last_value`, 17개 Flyway 마이그레이션 체크섬, 스키마/기본 ACL, `ziper_app` 권한 및 `flyway_schema_history` 차단을 전수 대조해 100% 일치를 확인했다.
   - 쌍 배포 직전 싱가포르 DB에 추가 쓰기가 있었는지 재확인해 변경분이 있으면 최종 재동기화한 뒤 전환한다.

## 대안

- **애플리케이션 레벨 Dual-Write (양쪽 DB 동시 연결)**: JPA `IDENTITY`/시퀀스 PK 충돌, 한쪽 커밋 실패 시 데이터 분열, 쓰기 지연 악화 등 위험과 복잡도가 커 제외한다.
- **싱가포르 DB를 먼저 삭제 후 재생성**: 복원 문제 발생 시 원본 롤백 경로가 사라지므로 금지한다.

## 영향과 롤백

- **롤백**: 전환 직후 문제가 생기면 구 싱가포르 DB가 그대로 살아 있으므로 `config/production.json`의 `secretVersions`를 `6` / `1` / `1`로 되돌려 재배포하거나, 홈 `deploy.sh` 자동 롤백으로 이전 설정 묶음을 복구한다.
- **정리(Contract)**: 며칠간 서울 DB 운영 안정화 확인 후 구 싱가포르 프로젝트를 Pause(삭제 대신 Pause로 백업 보존)하고, 구 Secret Manager 버전(`6`, `1`)을 `disable`한다.
- **백업 리전 참고**: `ziper-backup`(Cloud Run `asia-southeast1`)은 새벽 03:00–06:00 예약 전환 및 홈 장애 시에만 동작하므로 평시 트래픽의 대부분을 차지하는 한국 홈서버 기준 서울 DB 배치가 전체 지연 측면에서 유리하다.
