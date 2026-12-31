# nq-report

미국 증시(나스닥·S&P 지수/선물, 빅테크 종목) 개인 투자 연구용 정적 사이트. 투자 권유 아님.
GitHub Pages가 `main` 브랜치를 그대로 서빙한다: https://vx1224.github.io/nq-report/

## 구조

- `index.html` — `dashboard.html`로 넘기기만 한다
- `theme.html` — 예전 첫 화면(테마 리포트). 어디에서도 링크하지 않는다. Tailwind CDN + 인라인 JS 약 3,000줄. 읽는 데이터: `data/market_data.json`, `data/universe.json`, `data/ai_summary.json`
- `dashboard.html` — 메인 페이지 (주로 이걸 관리). 사이드바 대시보드 (시장 동향, 섹터 히트맵, 실적 전망, 13F 거장, AI 펀드 스코어, 뉴스, 백테스트). 순수 CSS 변수 + 해시 라우팅(`#market`, `#aihf` …)
- `scripts/*.py` — 데이터 수집. GitHub Actions가 돌리고 결과 JSON을 `main`에 커밋한다
- `data/*.json` — 스크립트 출력. 손으로 고치지 않는다 (다음 실행에서 덮어써짐)
- `ai_fund/state.json` — AI 펀드 상태 (`scripts/ai_fund.py`)

## 스크립트 → 데이터 → 워크플로

| 스크립트 | 출력 | 워크플로 / 주기 |
|---|---|---|
| update_market.py, update_intraday.py, update_options.py | market_data, intraday, options | update-market.yml, 프리마켓~동부 16:45 10분마다(한 작업이 되풀이하고 5시간마다 다음 작업을 직접 시작), 그 외 몇 시간마다. 옵션은 30분마다. GitHub 예약이 몇 시간씩 늦어서 positions.yml(08:30)과 market-env.yml(16:45)도 여기서 시작하고, 두 파일의 예약은 예비. 봇이 시작한 작업 뒤에는 workflow_run 이 안 걸려서, 각 파일의 `Start what follows` 단계가 다음 작업과 디스코드 알림을 직접 시작한다 |
| ai_summary.py | ai_summary | ai-summary.yml, calendar.yml 이 끝나면 |
| ai_fund.py | hedge_fund, hf_checks, ai_fund/state | ai-hedge-fund.yml (market-env.yml 이 끝나면), ai-fund-check.yml. 금리·물가는 market_env.json 을 읽어 판단에 함께 넣음. state/hedge_fund 의 `open` 은 같은 판단을 다음 날 시가에 체결하는 비교용 펀드(2026-12-22 시작, AI 추가 호출 없음) |
| ai_score.py | ai_calls(판단 기록, 계속 쌓임: 지우지 말 것), ai_score(1주·1개월·3개월 성적, 매수·매도 의견은 이미 떨어진 종목·버티는 종목으로도 나눔) | ai-hedge-fund.yml 안에서 펀드 다음에. AI 에게 준 자료는 ai_fund.py 가 data/ai_inputs/월.jsonl 에 남김 |
| update_news.py | news | news.yml, 3시간마다 |
| market_env.py | market_env | market-env.yml, 평일 장 마감 후(동부 16:45). 공포·탐욕 지수는 CNN 값 공개 기록(GitHub JakeLaoyu/fear-greed-index)을 update-market.yml 이 30분마다 확인(`--fg`), 못 받으면 자체 계산 |
| econ_calendar.py, fundamentals.py | calendar (전 종목 다음 실적일 next_earnings 포함), fundamentals (종목별 EPS·분기 실적, `e` = 다음 회계연도 예상 EPS 의 지금·7·30·60·90일 전 값. 통화가 섞여 있어 변화율로만 쓴다) | calendar.yml, 평일은 market-env.yml 이 끝나면·주말 동부 16:45 |
| positions.py | positions (선물 미결제약정 log 는 날마다 쌓임: 지우지 말 것) | positions.yml, 평일 동부 8:30·금 16:15. NQ·ES·RTY·YM 의 CFTC 포지션 + QQQ·SPX·IWM·DIA 옵션(선물 옵션은 무료 자료 없음) |
| update_13f.py | 13f | update-13f.yml, 매일 |
| backtest_score.py | backtest | backtest.yml, 매주 금 |
| build_universe.py | universe, sectors (야후 섹터, 13F 도 씀) | update-universe.yml, 매주 일 |
| notify.py | notify_state | notify.yml (디스코드 알림, 워크플로 실패 알림) |

- `scripts/llm.py`: 무료 LLM을 성능 순으로 이어 쓰는 공통 호출 (`DEFAULT_CHAIN`: Gemini 3.6 Flash → Cerebras → Groq → OpenRouter → Gemini Lite). 한도 초과면 다음으로 넘어감. 키 없는 곳은 건너뜀
- `backtest_score.py`는 `theme.html`의 `autoScores` + `calculateCompositeScore`를 그대로 옮긴 것: 점수 로직을 바꾸면 둘 다 고친다
- 매매 비용(편도 0.12%)은 `ai_fund.py`와 `backtest_score.py`의 `COST_BPS`, `dashboard.html` 운용 현황의 안내 문구를 함께 바꾼다
- `build_universe.py`의 테마 키는 `theme.html`의 `themeCatalog` 키와 같아야 한다
- 시크릿(GitHub Settings → Secrets): GEMINI_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY, CEREBRAS_API_KEY, FRED_API_KEY, OPENFIGI_API_KEY, SEC_USER_AGENT, DISCORD_WEBHOOK_URL(작업 실패·데이터 오류), DISCORD_TRADES_WEBHOOK_URL(AI 펀드 매매), DISCORD_NEWS_WEBHOOK_URL(공시·공포탐욕 극단·매일 경제 일정 요약, 이것만은 기본 채널로 안 감), DISCORD_POSITIONS_WEBHOOK_URL(선물·옵션 포지션, 없으면 안 보냄). 전용 채널이 없으면 기본 채널로 감

## 작업 규칙

- 설명과 UI 문구는 한국어
- 유료 API 금지: 무료 티어만 쓴다
- 푸시 전에 `git pull --rebase`: 봇이 10~60분마다 `data/`를 커밋하므로 `main`이 자주 앞서 있다
- 화면을 바꾸면 PC와 모바일(375px) 둘 다 확인. 로컬 미리보기: `py -m http.server 8765` 후 `http://127.0.0.1:8765/dashboard.html`
- 종목이 나오는 표의 줄에는 `pk(티커)`를 붙인다. 누르면 종목 옆 창(`peek`)이 열리고, 뒤로 가기나 Esc 로 닫힌다. 첫 화면의 TOP 10·관심종목은 옆의 차트를 바꾸는 `selectStock`을 쓴다
- 새 카드에는 `kindTag()`로 숫자의 성격(발표·공시·계산값·추정·분석가 예상·AI 의견·모의 투자·과거 시험)을 붙인다
- 디자인: 무채색 그래파이트 배경, 강조색은 파랑 하나, 색은 상승/하락과 차트에만. 한글은 Pretendard, 숫자는 JetBrains Mono. 그라데이션·글로우·이모지 아이콘 금지
- 이 PC에서 `python`은 Windows Store 껍데기라 `py`를 쓴다. 테스트·린터 설정은 없다
