# 문서 지도

작업 전에 이 문서를 읽고 실제 코드·설정·스크립트와 대조합니다. 구현과 문서는 같은 PR에서 수정합니다. 운영 검증을 로컬 검증으로 대신하지 않습니다.

| 문서 | 목적 | 변경 시 검토 |
| --- | --- | --- |
| [README](../README.md) | 실행·검사·현재 범위 | 진입 명령, 도구 버전, 구현 상태 |
| [운영](operations.md) | 배포 전제·비밀 관리·장애 대응 | Worker 설정, 워크플로, 운영 절차 |
| [검증](verification.md) | 판정 조건과 실제 확인 범위 | 검사 실행, 운영 증거 추가 |
| [Nightly walkthrough](nightly-walkthrough-2026-11-06.md) | 2026-11-06 인계와 실환경 판정 | 실제 실행 결과와 추가 준비 사항 |
| [2026-11-07 nightly walkthrough](nightly-walkthrough-2026-11-07.md) | GHCR·WIF 준비, 차단 수정과 쌍 배포·반복의 실제 판정 | 실제 준비·배포·장애 실험의 범위를 구분하고 다음 실행 조건 반영 |

## 결정 이력

- [0001 홈서버의 분 단위 슬라이딩 윈도우와 서킷 브레이커](adr/0001-home-circuit-breaker.md)

장기적인 인프라·인증·일관성·장애 전환 결정은 ADR에 배경·결정·대안·영향과 한계를 남깁니다. 결정을 바꾸면 새 ADR로 대체 관계를 기록합니다.
- [0002 예약 운영과 운영 E2E 증거](adr/0002-scheduled-operation-and-e2e.md)
- [0003 소유자 리뷰와 관리자 bypass](adr/0003-owner-review-and-admin-bypass.md)
- [0004 SSH release 바이너리 입력을 WSL에 직접 전달](adr/0004-native-ssh-release-input.md)
- [0005 전송·로드 검증의 OCI config digest](adr/0005-portable-image-identity.md)
- [0006 공개 readiness의 제한된 준비 시간과 오류 분류](adr/0006-bounded-public-readiness.md)
- [0007 GHCR digest pull로 홈 이미지 전달](adr/0007-ghcr-home-delivery.md)

- [0008 비공개 Cloud Run 백업과 운영 장애 검증](adr/0008-private-cloud-run-and-production-e2e.md)

이번 운영 준비의 [계획](evidence/2026-11-07/plan.md)과 [결정 로그](evidence/2026-11-07/decisions.tsv)는 실제 실행 증거를 추가하며 유지합니다.

- [0009 예약 종료 후 기존 컨테이너 재기동](adr/0009-resume-after-scheduled-boot.md)

- [0010 Infra 소유자 개인의 PR 리뷰 예외](adr/0010-owner-only-review-bypass.md)

- [0011 기존 집어 컨테이너 재기동 정책의 정합](adr/0011-reconcile-existing-restart-policy.md)

- [0012 쌍 배포의 릴리스 식별과 시도별 알림 증거](adr/0012-paired-deployment-receipts.md)

- [0013 무료 Bot Fight Mode와 자동 상태 검사](adr/0013-free-bot-fight-mode-and-machine-probes.md)

- [0014 홈 이미지의 Registry manifest 식별과 Docker export 의존 제거](adr/0014-registry-manifest-identity-on-home.md)

- [0015 Secret Manager 고정 버전을 두 운영 origin의 단일 원본으로 사용](adr/0015-secret-manager-single-source.md) — 0008의 비밀 로컬 파일 공급을 대체

- [0016 홈 런타임 파일을 Docker named volume으로 공급](adr/0016-home-runtime-named-volumes.md) — 0009·0011의 부팅 후 재기동 전제를 보완

- [0017 외부 커스텀 도메인(Cloudflare for SaaS)의 `ziper-edge` Worker 경유 라우팅](adr/0017-custom-hostname-edge-routing.md)

- [0018 쌍 배포에서 홈(Flyway 실행) 선행 배포와 실패 Cloud Run revision 대체 허용](adr/0018-home-first-paired-deployment-order.md)

- [0019 홈 서킷 브레이커 Durable Object `ziper-home-v2` 전환 및 `apac-ne` 위치 힌트 적용](adr/0019-home-circuit-do-v2-apac-ne.md) — 0001의 고정 DO 이름(`ziper-home-v1`)을 대체

- [0020 Worker isolate의 `CLOSED` 라우팅 결정 단기(5초) 캐시 도입](adr/0020-worker-closed-decision-short-cache.md) — 0001의 PoP 캐시 미사용 결정을 5초 단기 `CLOSED` 캐시로 부분 개정

- [0021 서울 인접 Cloudflare 거점에서 Worker 실행](adr/0021-worker-placement-near-seoul.md)

- [0022 Cloudflare Free 한국 해외 우회 완화를 위한 임시 도쿄 Cloud Run 릴레이 및 웜업 크론 도입](adr/0022-tokyo-cloud-run-edge-relay.md) — 임시 완화 패치, 추후 근본 해결 및 제거 예정
- [0023 운영 PostgreSQL(Supabase) 서울(`ap-northeast-2`) 리전 이전](adr/0023-seoul-supabase-db-migration.md)
- [0024 비공개 Cloud Run 백업 `--cpu-boost` 활성화 및 앞단 타임아웃 계층 정합화](adr/0024-backup-cpu-boost-and-timeout-hierarchy.md) — 0001·0008·0022의 백업 CPU boost 및 요청 타임아웃 설정을 부분 개정
