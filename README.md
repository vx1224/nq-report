# nq-report

미국 주식(나스닥 중심) 시장 데이터, 기관 13F 보유종목, AI 시장 요약, AI 모의투자 펀드를 GitHub Actions로 매일 자동 수집해 대시보드로 보여주는 프로젝트입니다.

- 대시보드: https://vx1224.github.io/nq-report/
- 테마 리포트(예전 첫 화면): https://vx1224.github.io/nq-report/theme.html
- 수집 스크립트: `scripts/` (GitHub Actions `.github/workflows/`가 정해진 시간에 실행)
- 데이터: `data/*.json`
- AI 모의투자: `scripts/ai_fund.py`, 상태 `ai_fund/state.json` ([virattt/ai-hedge-fund](https://github.com/virattt/ai-hedge-fund) 구조 참고, 실제 주문 없음)

> **면책 고지:** 이 프로젝트는 투자권유가 아닌 개인 투자 연구용입니다. 데이터와 AI 의견은 틀릴 수 있으며, 투자 판단의 책임은 본인에게 있습니다.
