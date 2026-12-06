# 0021 서울 인접 Cloudflare 거점에서 Worker 실행

- 상태 — 채택. 운영 배포 후 실제 실행 위치와 지연을 검증한다.
- 날짜 — 2026-12-07
- 관계 — [ADR 0019](0019-home-circuit-do-v2-apac-ne.md)의 동북아 Durable Object 배치를 보완한다.

## 배경

한국 회선의 운영 요청에서 미국 로스앤젤레스와 시애틀의 Cloudflare 거점을 관측했다. 로스앤젤레스에서 처리한 닉네임 조회 5건의 응답 시간 중앙값은 538ms였고, Worker가 홈 서버 응답 헤더를 받기까지 걸린 시간의 중앙값은 371ms였다. 주 오리진은 한국에 있다. 2026-12-07 배포 전 Cloudflare 호출 분석에서 동북아 힌트를 사용한 운영 홈 서킷 Durable Object의 실제 처리 위치가 오사카(`KIX`)임을 확인했다.

## 결정

`ziper-edge`에 `placement.region: "aws:ap-northeast-2"`를 지정한다. 배포 설정 생성기가 이 값을 보존하도록 필수 필드로 검증한다. Cloudflare는 서울 리전과 지연이 낮은 Cloudflare 거점에서 Worker를 실행한다. 홈·백업 라우팅은 기존 Worker와 Durable Object가 담당한다.

## 대안

- 기본 Anycast 배치를 유지하면 사용자 요청 경로에 따라 Worker 실행 위치가 결정된다. 한국 홈 서버와 동북아 DO로부터 먼 거점에서도 요청을 처리할 수 있다.
- Smart Placement는 트래픽을 관측해 실행 위치를 선택한다. 주 오리진이 한국이라는 정보로 첫 배치 후보를 정할 수 있어 명시적 리전 힌트를 선택했다.

## 영향과 한계

사용자가 처음 접속하는 거점은 Anycast 경로를 따른다. 서울 인접 Worker 실행 힌트와 DO의 생성 시 동북아 힌트는 각각 적용된다. 배포 후 `CF-Placement`의 Worker 실행 거점과 Cloudflare 호출 분석의 DO 거점을 대조해 같은 권역인지 확인한다. 홈·백업 경로의 `origin;dur`와 전체 응답 시간, DO 캐시 미스의 `do;dur`도 비교한다. 절차는 [운영 문서](../operations.md#수동-배포)를 따른다.

[Cloudflare Worker Placement](https://developers.cloudflare.com/workers/configuration/placement/) · [Durable Object 위치 힌트](https://developers.cloudflare.com/durable-objects/reference/data-location/)
