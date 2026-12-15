@echo off
chcp 65001 > nul
cd /d "%~dp0"
rem MMS 구조 분석 (리뉴얼된 MMS 연동용): MMS구조분석 폴더의 HAR 파일에서 API 주소·보내는 모양·받는 모양만 뽑아 보고서(.txt)를 만듭니다.
rem  - MMS에 접속하지 않습니다. 보고서에는 비밀번호·토큰·쿠키·실제 태그 이름·값이 들어가지 않습니다 (글자 모양만).
rem  - HAR 파일 자체는 로그인 정보가 들어 있으므로 절대 보내지 말고, 보고서 .txt 만 보내 주세요.
if not exist "MMS구조분석" mkdir "MMS구조분석"
python server.py --mms-api "MMS구조분석"
pause
