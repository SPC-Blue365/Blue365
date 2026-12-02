@echo off
chcp 65001 > nul
cd /d "%~dp0"
rem Blue365 날씨 설정: 기상청 단기예보(공공데이터포털) 인증키 저장 — 키가 없으면 Open-Meteo(시범용)로 표시
rem  1) https://www.data.go.kr 로그인 → '기상청_단기예보 조회서비스' 활용신청 (무료·자동 승인)
rem  2) 마이페이지 → 개발계정 → '일반 인증키(Decoding)' 복사 → 아래 창에 붙여넣기
python server.py --weather-setup
pause
