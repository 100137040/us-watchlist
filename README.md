# 미국 관심종목 · 스윙 데스크 & 의원·공시 자동화 시스템

GitHub Actions(화~토 06:50 KST)로 미국 주식 시세·스윙 셋업·하원 의원 거래(PTR)·SEC 8-K/분기 재무를 자동 수집해 GitHub Pages 대시보드와 Gemini/NotebookLM 브리핑(`today_brief.md`)을 갱신하는 저장소입니다.

## 빠른 배포 가이드 (5분 설정)

1. **GitHub 저장소 생성 및 업로드**
   - 새 저장소(예: `us-watchlist`, Public 권장)를 만들고 이 압축 파일 안의 모든 파일을 최상위 폴더에 올립니다.
2. **GitHub Secrets 등록 (`Settings → Secrets and variables → Actions`)**
   - `APCA_KEY_ID`: Alpaca Paper Trading API Key (`PK...`)
   - `APCA_SECRET`: Alpaca Paper Trading Secret Key
   - `SEC_CONTACT`: SEC EDGAR User-Agent용 본인 이메일 (예: `you@example.com`, 미입력 시 SEC 수집만 건너뜀)
3. **GitHub Pages 활성화 (`Settings → Pages`)**
   - Source: `Deploy from a branch`
   - Branch: `main` / 폴더: `/docs` 선택 후 저장
4. **첫 실행 테스트**
   - `Actions` 탭 → `Daily US Watchlist Pipeline` → `Run workflow` 클릭 (최초 실행은 180일 일봉 캐시 생성으로 약 2~3분 소요, 이후 매일 증분 갱신은 1분 내 완료)
5. **대시보드 & Gemini 연동**
   - 웹 대시보드: `https://<깃허브아이디>.github.io/us-watchlist/`
   - Gemini / NotebookLM 웹 소스 URL: `https://<깃허브아이디>.github.io/us-watchlist/data/today_brief.md`

> 투자 권유가 아닌 정량 데이터 정리 도구입니다.
