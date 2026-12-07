@echo off
chcp 65001 > nul
cd /d "%~dp0"
rem MMS 태그 추출: MMS태그추출 폴더의 HAR(크롬이 기록한 파일)·복사한 글자에서 화면별 태그를 모아 CSV로 만듭니다.
rem MMS에는 접속하지 않습니다. 화면 이름 = 파일 이름.
if not exist "MMS태그추출" mkdir "MMS태그추출"
python server.py --mms-har "MMS태그추출"
pause
