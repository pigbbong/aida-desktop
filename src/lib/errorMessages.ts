import { createContext, useContext } from "react";
import type { AppLocale } from "../types/domain";

/**
 * 데스크톱과 분석 엔진의 오류 문장을 화면 언어로 바꾼다. 두 곳은 AIDA가 직접 쓴 고정 영어 문장을 돌려주므로 문장 틀로 맞춘다.
 * `{}`는 어떤 글이든(이름·숫자·엔진의 이유) 맞고, 같은 순서로 한국어 문장의 `{}`에 들어간다. 위에서부터 처음 맞는 것을 쓴다.
 * 엔진이 붙인 상세 설명과 틀에 없는 문장의 원문은 보이지 않는다(ui-foundation §8): 이름·경로·접속 정보가 들어 있을 수 있다. 할 일만 적는다.
 */
const KOREAN: ReadonlyArray<readonly [string, string]> = [
  // 데이터베이스 연결
  ["{} could not reach the configured database host. Check{}", "데이터베이스 서버에 연결하지 못했습니다. 호스트와 포트가 맞는지, 서버가 켜져 있는지, VPN이나 방화벽이 막고 있지 않은지 확인하세요."],
  ["{} rejected the supplied read-only authentication. Check{}", "데이터베이스가 로그인을 거절했습니다. 사용자 이름과 비밀번호, 그 계정의 권한을 확인하세요."],
  ["{} could not establish a trusted TLS connection. Check{}", "데이터베이스와 안전한 연결(TLS)을 맺지 못했습니다. 서버 인증서와 TLS 설정을 확인하세요."],
  ["{} did not allow this connection {}", "데이터베이스가 이 연결을 허용하지 않았습니다(접속 주소 또는 암호화 조건). 데이터베이스 관리자에게 허용을 요청하세요."],
  ["{} could not discover the selected database schema. Check{}", "데이터베이스의 테이블 목록을 읽지 못했습니다. 계정에 목록을 볼 권한이 있는지 확인하세요."],
  ["{} closed the connection during the operation. Check{}", "작업 중에 데이터베이스 연결이 끊겼습니다. 네트워크나 VPN을 확인하고 다시 시도하세요. 일부만 저장된 결과는 없습니다."],
  ["{} could not complete this read-only database operation. Check{}", "데이터베이스가 이 작업을 끝내지 못했습니다. 연결 상태를 확인하고 다시 시도하세요."],
  ["Install Microsoft ODBC Driver 18 or 17 for SQL Server to connect directly.", "SQL Server에 연결하려면 Microsoft ODBC Driver 18 또는 17을 설치하세요."],
  ["Database host, port, database and user must be valid.", "호스트, 포트, 데이터베이스 이름, 사용자 이름을 확인하세요."],
  ["{}atabase password must contain 1 to 4096 characters.", "데이터베이스 비밀번호를 입력하세요."],
  ["The database password is unavailable in Windows Credential Manager.", "저장된 데이터베이스 비밀번호를 찾지 못했습니다. 데이터를 다시 연결하세요."],
  ["The saved database {} invalid.", "저장된 데이터베이스 연결 정보가 올바르지 않습니다. 데이터를 다시 연결하세요."],
  ["{}atabase TLS mode is invalid for {}", "이 데이터베이스에서 쓸 수 없는 TLS 설정입니다. 다른 설정을 고르세요."],
  ["SQL Server verifies certificates through the Windows certificate store; {}", "SQL Server는 Windows 인증서 저장소로 확인하므로 CA 인증서 파일을 쓰지 않습니다. 파일 칸을 비우세요."],
  ["The CA certificate file must be a PEM certificate {}", "CA 인증서는 PEM 파일(.crt 또는 .pem)이어야 합니다."],
  ["The CA certificate file {}", "CA 인증서 파일을 읽지 못했습니다. 파일이 있는지, 1MB보다 작은지 확인하세요."],
  ["The direct database connection is no longer available.", "데이터베이스 연결 정보를 찾지 못했습니다. 데이터를 다시 연결하세요."],
  // Windows ODBC
  ["The Windows ODBC DSN could not reach its database server. {}", "데이터베이스 서버에 연결하지 못했습니다. 서버가 켜져 있는지, VPN이나 방화벽이 막고 있지 않은지 확인하세요."],
  ["ODBC could not reach the database server. {}", "데이터베이스 서버에 연결하지 못했습니다. 서버가 켜져 있는지, VPN이나 방화벽이 막고 있지 않은지 확인하세요."],
  ["The Windows ODBC DSN could not establish the database TLS connection. {}", "데이터베이스와 안전한 연결(TLS)을 맺지 못했습니다. 서버 인증서와 드라이버의 TLS 설정을 확인하세요."],
  ["ODBC could not establish a trusted TLS connection. {}", "데이터베이스와 안전한 연결(TLS)을 맺지 못했습니다. 서버 인증서와 드라이버의 TLS 설정을 확인하세요."],
  ["The Windows ODBC DSN reached the database, but its read-only authentication was rejected. {}", "데이터베이스가 로그인을 거절했습니다. Windows ODBC 설정의 로그인 정보와 권한을 확인하세요."],
  ["ODBC authentication was rejected. {}", "데이터베이스가 로그인을 거절했습니다. Windows ODBC 설정의 로그인 정보와 권한을 확인하세요."],
  ["The configured Windows ODBC DSN or its x64 driver is unavailable. {}", "Windows ODBC 데이터 원본(DSN)이나 64비트 드라이버를 찾지 못했습니다. DSN 이름과 드라이버 설치를 확인하세요."],
  ["ODBC could not find the configured DSN or its x64 Windows driver. {}", "Windows ODBC 데이터 원본(DSN)이나 64비트 드라이버를 찾지 못했습니다. DSN 이름과 드라이버 설치를 확인하세요."],
  ["Unable to connect using this Windows ODBC DSN. {}", "이 ODBC 데이터 원본으로 연결하지 못했습니다. 드라이버, 네트워크, 로그인 정보를 확인하세요."],
  ["ODBC could not connect through the configured Windows DSN. {}", "이 ODBC 데이터 원본으로 연결하지 못했습니다. 드라이버, 네트워크, 로그인 정보를 확인하세요."],
  ["Enter the name of a configured Windows ODBC DSN, {}", "연결 문자열이 아니라 Windows에 등록한 ODBC 데이터 원본(DSN)의 이름을 입력하세요."],
  ["The configured ODBC data source has no visible user tables.", "이 ODBC 데이터 원본에서 볼 수 있는 테이블이 없습니다."],
  ["The ODBC Data Source {} was connected without a known database type, {}", "ODBC 데이터 {}의 데이터베이스 종류를 알 수 없어 분석할 수 없습니다. 다시 연결하면서 종류를 고르세요."],
  // MongoDB(NoSQL 프로젝트): 분석 엔진(mongo_source)과 데스크톱(contracts/nosql.rs)이 쓰는 문장
  ["AIDA could not reach the MongoDB server. {}", "MongoDB 서버에 연결하지 못했습니다. 호스트와 포트가 맞는지, 서버가 켜져 있는지, VPN이나 방화벽이 막고 있지 않은지 확인하세요."],
  ["The MongoDB address could not be resolved. {}", "MongoDB 주소를 찾지 못했습니다. SRV 주소(클러스터 호스트 이름)를 확인하세요."],
  ["MongoDB rejected the user name or password.", "MongoDB가 로그인을 거절했습니다. 사용자 이름, 비밀번호, 인증 DB를 확인하세요."],
  ["The MongoDB account is not allowed to read this database.", "이 MongoDB 계정에는 이 데이터베이스를 읽을 권한이 없습니다. 읽기 권한이 있는 계정으로 연결하세요."],
  ["MongoDB host may contain letters, digits, dots, hyphens and brackets only.", "호스트에는 영문자, 숫자, 점, 하이픈, 대괄호만 쓸 수 있습니다."],
  ["MongoDB port must be an integer from 1 to 65535.", "포트는 1에서 65535 사이의 정수로 적으세요."],
  ["Give the MongoDB port in its own field, not in the host.", "포트는 호스트 칸이 아니라 포트 칸에 적으세요."],
  ["An SRV address has no port; the DNS record gives it.", "SRV 주소에는 포트를 적지 않습니다. 포트는 DNS 기록이 알려 줍니다."],
  ["An SRV address (mongodb+srv) always uses TLS; choose REQUIRED.", "SRV 주소(mongodb+srv)는 늘 TLS를 씁니다. TLS를 \"사용 (인증서 검증)\"으로 고르세요."],
  ["The MongoDB database name contains a character MongoDB does not allow.", "데이터베이스 이름에 MongoDB가 허용하지 않는 글자가 있습니다."],
  ["MongoDB username must be text of at most 255 characters.", "사용자 이름은 255자까지 쓸 수 있습니다."],
  ["MongoDB authSource contains a character used in connection strings.", "인증 DB 이름에 연결 주소에서 쓰는 글자가 있습니다. 이름을 확인하세요."],
  ["Enter the MongoDB user name for this password.", "비밀번호를 쓰려면 사용자 이름도 적으세요."],
  ["MongoDB password must {}", "비밀번호는 4096자까지 쓸 수 있습니다."],
  ["The MongoDB password is unavailable in Windows Credential Manager. {}", "저장된 MongoDB 비밀번호를 찾지 못했습니다. 이 데이터베이스를 다시 연결하세요."],
  ["The MongoDB driver is missing from this AIDA build.", "이 AIDA에는 MongoDB 연결 부품이 없습니다. AIDA를 다시 설치하세요."],
  ["MongoDB could not run the request.", "MongoDB가 요청을 처리하지 못했습니다. 잠시 뒤 다시 시도하세요."],
  // Google Cloud
  ["This PC has no gcloud login. Run '{}' first.", "이 PC에 gcloud 로그인이 없습니다. 먼저 {}을 실행하세요."],
  ["This PC's gcloud login file is incomplete. Run '{}' again.", "이 PC의 gcloud 로그인 정보가 온전하지 않습니다. {}을 다시 실행하세요."],
  ["This PC's gcloud login {}", "이 PC의 gcloud 로그인을 쓸 수 없습니다. 다시 로그인하거나 서비스 계정 키 파일을 쓰세요."],
  ["Google Cloud could not be reached{}", "Google Cloud에 연결하지 못했습니다. 네트워크 연결을 확인하세요."],
  ["Google Cloud did not accept the sign-in{}", "Google Cloud가 로그인을 받아들이지 않았습니다. 다시 로그인하거나 새 키 파일을 쓰세요."],
  ["Google Cloud did not answer within the time limit.", "Google Cloud가 제한 시간 안에 답하지 않았습니다. 잠시 뒤 다시 시도하세요."],
  ["The Google account has no permission for {}. {}", "이 Google 계정에 필요한 권한이 없습니다. 프로젝트 관리자에게 BigQuery 읽기 권한을 요청하세요."],
  ["Google Cloud could not find {}. {}", "Google Cloud에서 찾지 못했습니다. 프로젝트 ID가 맞는지, 데이터 세트와 테이블이 지워지지 않았는지 확인하세요."],
  ["Google Cloud refused {}: {}", "Google Cloud가 요청을 거절했습니다. 연결 정보와 계정의 권한을 확인하세요."],
  ["The Google Cloud key for this connection is unavailable {}", "이 연결의 Google Cloud 키를 찾지 못했습니다. 키 파일로 다시 연결하세요."],
  ["Choose the service account key file.", "서비스 계정 키 파일을 고르세요."],
  ["The service account key is larger than Windows Credential Manager can hold.", "키가 너무 커서 Windows 자격 증명 관리자에 저장할 수 없습니다."],
  ["The service account key file could not be read.", "서비스 계정 키 파일을 읽지 못했습니다."],
  ["The service account key {}", "Google Cloud 서비스 계정 키 파일(JSON)이 아니거나 내용이 온전하지 않습니다. 키 파일을 다시 받으세요."],
  ["This file is not a Google Cloud service account key.", "Google Cloud 서비스 계정 키 파일이 아닙니다."],
  ["The key is not a Google Cloud service account key (JSON).", "Google Cloud 서비스 계정 키 파일이 아닙니다."],
  ["The Google Cloud project ID is invalid.", "Google Cloud 프로젝트 ID를 확인하세요."],
  // 저장된 클라우드 계정(설정 > 클라우드 계정)
  ["The cloud account is no longer saved.", "저장된 클라우드 계정을 찾지 못했습니다. 설정 > 클라우드 계정에서 확인하고 다시 고르세요."],
  ["The cloud account of this connection is no longer saved. {}", "이 데이터가 쓰던 클라우드 계정이 지워졌습니다. 클라우드 데이터를 다시 연결하세요."],
  ["The saved cloud account uses a different sign-in method.", "저장된 계정의 로그인 방식과 다릅니다. 계정을 다시 고르세요."],
  ["The Google Cloud key of this account is unavailable {}", "이 계정의 Google Cloud 키를 찾지 못했습니다. 설정 > 클라우드 계정에서 키를 바꾸세요."],
  ["This key belongs to a different service account. {}", "다른 서비스 계정의 키입니다. 새 클라우드 계정으로 추가하세요."],
  ["This cloud account is used by a project. {}", "이 계정을 쓰는 프로젝트가 있습니다. 그 프로젝트에서 클라우드 데이터를 먼저 빼세요."],
  ["This cloud account does not use a key.", "이 계정은 키를 쓰지 않습니다."],
  ["Unable to register the database connection, and the previous database credential could not be restored. {}", "연결을 저장하지 못했고 이전 로그인 정보도 되돌리지 못했습니다. 이 데이터를 다시 연결하세요."],
  ["The BigQuery query size limit must be between 10 MB and 10 TB.", "질의 하나의 조회량 상한은 10MB에서 10TB 사이로 정하세요."],
  ["This query would read {} in BigQuery, more than the {} limit set for this connection. {}", "이 질의는 BigQuery에서 {}를 읽습니다. 이 연결에 정한 상한 {}보다 많아 실행하지 않았습니다. 기간이나 컬럼을 좁히거나 상한을 늘리세요."],
  ["BigQuery did not say how much this query would read, so AIDA did not run it.", "BigQuery가 이 질의의 조회량을 알려 주지 않아 실행하지 않았습니다."],
  ["This project has more than {} BigQuery tables; AIDA cannot list them all.", "이 프로젝트에는 BigQuery 테이블이 {}개보다 많아 목록을 모두 보여 줄 수 없습니다."],
  ["BigQuery reads dates in a named time zone, {}", "BigQuery는 1시간 단위의 시간대만 쓸 수 있습니다. 설정에서 기준 시간대를 바꾸세요."],
  ["BigQuery could not check this query: {}", "BigQuery가 이 질의를 확인하지 못했습니다. 다시 시도하거나 질문을 더 구체적으로 적어 보세요."],
  ["BigQuery stopped the query: {}", "BigQuery가 질의를 멈췄습니다. 기간이나 조건을 넣어 질문을 더 구체적으로 적어 보세요."],
  ["BigQuery could not complete this read-only operation: {}", "BigQuery가 이 작업을 끝내지 못했습니다. 다시 시도하고, 계속되면 연결 정보와 권한을 확인하세요."],
  // 모델
  ["{} rejected the API key. {}", "{}가 API 키를 거절했습니다. 설정에서 키를 확인하거나 바꾸세요."],
  ["{} is limiting requests for this account right now. {}", "{}가 지금 이 계정의 요청을 제한하고 있습니다. 잠시 뒤 다시 시도하세요."],
  ["The {} account has no remaining quota or billing credit.", "{} 계정에 남은 사용량이나 결제 한도가 없습니다."],
  ["{} did not answer in time. {}", "{}가 제한 시간 안에 답하지 않았습니다. 네트워크를 확인하고 다시 시도하세요."],
  ["{} could not be reached or is temporarily unavailable. {}", "{}에 연결하지 못했습니다. 네트워크를 확인하고 다시 시도하세요."],
  ["The selected {} model is not available for this {} account. {}", "고른 {} 모델을 이 계정에서 쓸 수 없습니다. 설정에서 다른 모델을 고르세요."],
  // 뒤의 이유는 모델이 답을 고칠 때 보는 영어 글이다(LlmError의 detail). 화면이 따로 알릴 일이 있는 이유만 앞에 둔다.
  ["The {} model could not produce a valid analysis plan for this request.{}", "모델이 이 질문의 계산 방법을 만들지 못했습니다. 다시 시도하거나, 여러 가지를 한 번에 물었다면 나눠서 물어보세요."],
  ["The {} model returned a response AIDA could not use. The model declined the request.", "모델이 이 요청에 답하지 않았습니다. 질문을 바꿔 보세요."],
  ["The {} model returned a response AIDA could not use.{}", "모델의 답을 쓸 수 없었습니다. 다시 시도하세요."],
  ["The analysis reached its {} usage limit for one run. The project metadata is too large {}", "이 프로젝트의 테이블과 설명이 모델에 보낼 수 있는 크기를 넘었습니다. 데이터를 나누거나 다른 모델을 고르세요."],
  ["The analysis reached its {} usage limit for one run.", "한 번의 분석에 쓸 수 있는 모델 사용량을 넘었습니다. 질문을 나눠 보세요."],
  ["The project metadata is too large {}", "이 프로젝트의 테이블과 설명이 모델에 보낼 수 있는 크기를 넘었습니다. 데이터를 나누거나 다른 모델을 고르세요."],
  ["Register an {} API key in Settings first.", "먼저 설정에서 {} API 키를 등록하세요."],
  ["Register {} API key {}", "설정에서 API 키를 다시 등록하세요."],
  ["Select a {} model in Settings{}", "설정에서 {} 모델을 고르세요."],
  ["The {} connection is not configured. {}", "연결된 모델이 없어 질문을 계산하지 않았습니다."],
  ["Choose a {} model from the list. {}", "목록에서 {} 모델을 고르세요. 연결 확인을 누르면 목록을 다시 가져옵니다."],
  ["The {} API key changed while it was being checked. {}", "확인하는 동안 {} API 키가 바뀌었습니다. 다시 확인하세요."],
  ["The {} API key could not be verified.", "{} API 키를 확인하지 못했습니다."],
  ["{} API key is unavailable in Windows Credential Manager. {}", "저장된 API 키를 찾지 못했습니다. 설정에서 다시 등록하세요."],
  ["The saved {} API key is invalid. {}", "저장된 {} API 키가 올바르지 않습니다. 설정에서 다시 등록하세요."],
  ["{} rejected the analysis request.{}", "{}가 분석 요청을 거절했습니다."],
  ["Windows Credential Manager could not {}", "Windows 자격 증명 관리자를 쓰지 못했습니다. 다시 시도하세요."],
  // ChatGPT 구독 로그인. 설정·채팅이 종류를 알아보는 문장(로그인 필요·바뀜·사용 한도·플랜 불가)은 할 일을 따로 보이므로 사실만 적는다.
  ["The ChatGPT sign-in is no longer valid. {}", "ChatGPT 로그인이 더는 유효하지 않습니다."],
  ["The ChatGPT sign-in is unavailable in Windows Credential Manager. {}", "저장된 ChatGPT 로그인을 찾지 못했습니다."],
  ["Sign in with ChatGPT in Settings{}", "ChatGPT로 로그인하지 않았습니다."],
  ["The ChatGPT sign-in changed while {}", "요청을 기다리는 사이 ChatGPT 로그인이 바뀌었습니다."],
  ["The ChatGPT plan usage limit was reached. {}", "ChatGPT 플랜의 사용 한도에 도달했습니다."],
  ["This ChatGPT account cannot use its plan in other apps. {}", "이 ChatGPT 계정은 다른 앱에서 플랜을 쓸 수 없습니다."],
  ["The ChatGPT plan does not support {}", "ChatGPT 플랜이 이 요청을 받지 않았습니다. 다시 시도하세요."],
  ["The ChatGPT plan could not be checked.", "ChatGPT 플랜을 확인하지 못했습니다. 다시 로그인하세요."],
  ["Select a GPT model for the ChatGPT plan {}", "설정에서 ChatGPT 플랜으로 쓸 GPT 모델을 고르세요."],
  ["A ChatGPT plan can only connect GPT models.", "ChatGPT 플랜으로는 GPT 모델만 쓸 수 있습니다."],
  ["ChatGPT sign-in was canceled.", "ChatGPT 로그인을 취소했습니다."],
  ["ChatGPT sign-in timed out. {}", "ChatGPT 로그인이 10분 안에 끝나지 않았습니다. 다시 로그인하세요."],
  ["ChatGPT sign-in was not allowed. {}", "ChatGPT 로그인에서 AIDA의 사용을 허용하지 않았습니다. 다시 로그인하고 허용하세요."],
  ["ChatGPT sign-in did not allow AIDA to use the ChatGPT plan. {}", "ChatGPT 로그인에서 AIDA가 플랜을 쓰도록 허용하지 않았습니다. 다시 로그인하고 허용하세요."],
  ["ChatGPT sign-in could not reach OpenAI. {}", "ChatGPT 로그인 중 OpenAI에 연결하지 못했습니다. 네트워크를 확인하고 다시 시도하세요."],
  ["ChatGPT sign-in could not be completed. {}", "ChatGPT 로그인을 마치지 못했습니다. 다시 로그인하세요."],
  ["Start the ChatGPT sign-in again.", "ChatGPT 로그인을 다시 시작하세요."],
  ["AIDA could not prepare the ChatGPT sign-in on this PC.", "이 PC에서 ChatGPT 로그인을 준비하지 못했습니다. 다시 시도하세요."],
  ["The ChatGPT sign-in returned an unusable token.", "ChatGPT 로그인을 마치지 못했습니다. 다시 로그인하세요."],
  ["AIDA could not open the browser.", "브라우저를 열지 못했습니다. Windows의 기본 브라우저 설정을 확인하세요."],
  ["The ChatGPT credential reference is invalid.", "저장된 ChatGPT 로그인을 찾지 못했습니다. 설정에서 ChatGPT로 다시 로그인하세요."],
  // 질문의 계산
  ["The analysis ran past its time limit and was stopped.", "제한 시간 안에 끝나지 않아 분석을 멈췄습니다. 기간이나 조건을 좁혀 보세요."],
  ["The query ran longer than {} seconds and was stopped.", "계산이 {}초 안에 끝나지 않아 멈췄습니다. 여러 계산을 한 번에 물었다면 나눠서 물어보세요. 데이터베이스라면 테이블이나 컬렉션을 잇는 컬럼에 인덱스가 있는지 확인하세요."],
  ["The query needed more memory than is available.", "계산에 필요한 메모리가 부족합니다. 기간이나 조건을 좁혀 보세요."],
  ["{} because available memory was exhausted.", "계산에 필요한 메모리가 부족합니다. 기간이나 조건을 좁혀 보세요."],
  ["{} because {} temporary storage {}failed.", "계산 중에 파일이나 임시 저장 공간을 쓰지 못했습니다. 디스크의 남은 공간을 확인하세요."],
  ["{} Check available memory or storage space and try again.", "계산을 끝내지 못했습니다. 메모리와 디스크의 남은 공간을 확인하고 다시 시도하세요."],
  ["The query used a column that is not in the data ({}).", "데이터에 없는 컬럼({})을 써서 계산하지 못했습니다. 질문을 더 구체적으로 적어 보세요."],
  ["The query used a table that is not in the data ({}).", "데이터에 없는 테이블({})을 써서 계산하지 못했습니다. 질문을 더 구체적으로 적어 보세요."],
  ["The query used a function this database does not have ({}).", "이 데이터베이스에 없는 함수({})를 써서 계산하지 못했습니다. 다시 시도하세요."],
  ["The query named a column that several of its tables have ({}).", "여러 테이블에 있는 컬럼({}) 가운데 어느 것인지 정하지 못했습니다. 테이블 이름을 넣어 질문해 보세요."],
  ["The query was not valid SQL.", "계산에 쓸 질의가 올바르지 않았습니다. 다시 시도하세요."],
  ["The query could not run on the data.", "이 데이터에서 계산을 실행하지 못했습니다. 다시 시도하거나 질문을 바꿔 보세요."],
  ["A source file could not be read for this question.", "이 질문에 필요한 파일을 읽지 못했습니다. 파일이 옮겨졌거나 다른 프로그램이 쓰고 있지 않은지 확인하세요."],
  ["The ODBC data source could not be opened for this question.", "이 질문에 필요한 데이터베이스에 연결하지 못했습니다."],
  ["This question needs the answer to an earlier question {}", "앞 질문의 답이 있어야 계산할 수 있는데, 앞 질문을 계산하지 못했습니다."],
  ["This project's data sources do not share one query engine. {}", "이 프로젝트의 데이터는 함께 계산할 수 없습니다. 프로젝트 하나에는 데이터베이스 하나 또는 로컬 파일만 두세요."],
  ["This Project mixes data that cannot be queried together {}", "이 프로젝트의 데이터는 함께 계산할 수 없습니다. 프로젝트 하나에는 데이터베이스 하나 또는 로컬 파일만 두세요."],
  ["This Analysis Session has no Data Source with a registered analysis executor. {}", "이 프로젝트에 분석할 데이터가 없습니다. 먼저 파일이나 데이터베이스 테이블을 추가하세요."],
  ["A Data Source used by this analysis result is no longer available.", "이 답에 쓴 데이터가 프로젝트에 더는 없습니다."],
  ["Analysis requests must contain 1 to 4,000 characters.", "질문은 1자에서 4,000자 사이로 적어 주세요."],
  ["The analysis sidecar {}", "분석 엔진이 요청을 끝내지 못했습니다. 다시 시도하고, 계속되면 AIDA를 다시 열어 보세요."],
  ["The Python analysis sidecar {}", "분석 엔진이 응답하지 않습니다. AIDA를 다시 열어 보세요."],
  ["The sidecar {}", "분석 엔진이 요청을 끝내지 못했습니다. 다시 시도하고, 계속되면 AIDA를 다시 열어 보세요."],
  // 파일
  ["The local file cannot be {} because it is being used by another application or access is denied. {}", "다른 프로그램이 파일을 쓰고 있거나 읽을 권한이 없습니다. 그 프로그램을 닫고 다시 시도하세요."],
  ["The local file could not be {}", "파일을 읽지 못했습니다. 파일이 옮겨지거나 지워지지 않았는지 확인하세요."],
  ["The selected local file is empty and cannot be detected.", "빈 파일입니다."],
  ["A local file is required; directories are not supported yet.", "폴더가 아니라 파일을 고르세요."],
  ["The local file has {} header row.", "첫 줄에 컬럼 이름이 있어야 합니다."],
  ["The local file contains an inconsistent delimited row.", "줄마다 칸 수가 다릅니다. 파일의 구분자와 따옴표를 확인하세요."],
  ["The local text file encoding could not be detected. {}", "파일의 글자 인코딩을 알 수 없습니다. 읽기 설정에서 UTF-8, CP949 등을 직접 고르세요."],
  ["The local text file {}", "고른 인코딩으로 읽을 수 없는 글자가 있습니다. 읽기 설정에서 다른 인코딩을 고르세요."],
  ["The local JSON{} malformed{}", "JSON 형식이 올바르지 않습니다."],
  ["The local JSON{}", "JSON 파일을 읽지 못했습니다."],
  ["JSON {}", "표로 읽을 수 없는 JSON입니다. 객체의 목록이어야 합니다."],
  ["The local Parquet file {}", "Parquet 파일을 읽지 못했습니다. 파일이 손상됐거나 지원하지 않는 형식입니다."],
  ["Select a local SQLite database file.", "SQLite 데이터베이스 파일을 고르세요."],
  ["The selected file is not a readable SQLite database.", "읽을 수 있는 SQLite 데이터베이스가 아닙니다."],
  ["The SQLite database has no user tables to add.", "이 SQLite 데이터베이스에는 추가할 테이블이 없습니다."],
  ["The SQLite database could not be opened read-only.", "SQLite 데이터베이스를 열지 못했습니다. 파일이 옮겨지거나 다른 프로그램이 쓰고 있지 않은지 확인하세요."],
  // 프로젝트·채팅·대시보드
  ["This Local project accepts local files only. {}", "로컬 파일 프로젝트에는 파일만 추가할 수 있습니다. 데이터베이스나 클라우드는 새 프로젝트를 만드세요."],
  ["This RDB project accepts database connections only {}", "데이터베이스 프로젝트에는 데이터베이스만 추가할 수 있습니다. 파일이나 클라우드는 새 프로젝트를 만드세요."],
  ["This Cloud project accepts Google Cloud data only {}", "클라우드 프로젝트에는 Google Cloud 데이터만 추가할 수 있습니다. 파일이나 데이터베이스는 새 프로젝트를 만드세요."],
  ["A dashboard can hold up to {} cards.", "대시보드 하나에는 카드를 {}개까지 둘 수 있습니다."],
  ["The dashboard changed. Reopen it and arrange the cards again.", "그 사이 대시보드가 바뀌었습니다. 다시 열고 카드를 옮겨 주세요."],
  ["The dashboard{} is not available in this project.", "이 프로젝트에서 그 대시보드나 카드를 찾지 못했습니다."],
  ["This answer {}, so it cannot go on a dashboard.", "이 답은 다시 계산할 수 없어 대시보드에 넣을 수 없습니다."],
  ["This metric could not be recalculated, so it cannot go on a dashboard.", "이 지표를 계산하지 못해 대시보드에 넣을 수 없습니다."],
  ["This exact schema already has the global metadata profile '{}'. {}", "같은 구조의 공용 묶음 '{}'이 이미 있습니다. 그 묶음을 고치거나 적용하세요."],
  ["This global metadata profile requires the exact same column names and data types. {}", "컬럼 이름과 타입이 모두 같은 데이터에만 이 묶음을 적용할 수 있습니다."],
  ["A calculated value cannot hold another calculated value.", "계산 값 안에 다른 계산 값을 넣을 수 없습니다."],
  ["A total or an average needs a number field.", "합계와 평균은 숫자 필드로만 계산할 수 있습니다."],
  ["Greater or less than conditions need a number field.", "크다·작다 조건은 숫자 필드에만 쓸 수 있습니다."],
  ["A number field is compared with numbers.", "숫자 필드는 숫자와 비교하세요."],
  ["A true/false field is compared with true or false.", "참/거짓 필드는 true 또는 false와 비교하세요."],
  ["An ID (ObjectId) field can only be checked for having a value in a card condition.", "ID(ObjectId) 필드는 카드 조건에서 값이 있는지·없는지만 볼 수 있습니다."],
  ["Limit a date or time field with the period, not a condition.", "날짜 필드는 조건이 아니라 날짜 조건으로 정하세요."],
  ["Give each calculated value its own name.", "계산 값마다 다른 이름을 붙이세요."],
  ["Choose a dashboard or name a new one.", "대시보드를 고르거나 새 이름을 적으세요."],
  ["Choose at least one chart to add.", "넣을 결과를 하나 이상 고르세요."],
  ["Dashboard names must contain 1 to {} characters.", "대시보드 이름은 1자에서 {}자 사이로 적으세요."],
  ["Card names must contain at most {} characters.", "카드 이름은 {}자까지 쓸 수 있습니다."],
  ["Workspace names must contain 1 to 80 characters.", "프로젝트 이름은 1자에서 80자 사이로 적으세요."],
  ["This result has no chart whose look can be changed.", "이 결과에는 모양을 바꿀 수 있는 차트가 없습니다."],
  ["This table cannot be read for a dashboard card.", "이 테이블은 대시보드 카드에 쓸 수 없습니다."],
  ["Each value meaning needs both a value and an explanation.", "값마다 값과 뜻을 모두 적으세요."],
  ["Choose the time zone as UTC, local time or an offset such as +09:00.", "시간대는 UTC, 현지 시간, 또는 +09:00 같은 시차로 고르세요."],
  ["Enter a global metadata profile name {}", "공용 묶음의 이름을 1자에서 120자 사이로 적으세요."],
  ["This Project already analyzes {}. A Project analyzes one database{}", "이 프로젝트는 이미 {}를 분석합니다. 다른 데이터베이스는 새 프로젝트에서 연결하세요."],
  ["This Windows ODBC DSN is already connected {}", "이 ODBC 데이터 원본은 이미 이 프로젝트에 연결돼 있습니다. 데이터 목록에서 테이블을 여세요."],
  ["The selected database type ({}) does not match the database this ODBC data source connects to ({}). {}", "고른 데이터베이스 종류({})가 이 ODBC 데이터 원본의 데이터베이스({})와 다릅니다. 맞는 종류를 고르세요."],
  ["The database account can connect, but no readable tables were discovered.", "연결은 됐지만 이 계정으로 읽을 수 있는 테이블이 없습니다. 계정의 권한을 확인하세요."],
  ["Choose at least one table to add.", "추가할 테이블을 하나 이상 고르세요."],
  ["The database table is no longer visible {}", "이 테이블이 더는 보이지 않습니다. 테이블이 지워졌거나 권한이 바뀌지 않았는지 확인하세요."],
  ["The ODBC table is no longer visible {}", "이 테이블이 더는 보이지 않습니다. 테이블이 지워졌거나 권한이 바뀌지 않았는지 확인하세요."],
  ["The SQLite table no longer exists. {}", "이 테이블이 더는 없습니다. SQLite 파일을 다시 연결하세요."],
  ["The selected text encoding does not produce a supported CSV or TSV structure.", "고른 인코딩으로는 표를 읽을 수 없습니다. 다른 인코딩을 고르세요."],
  ["Event stream mode needs a timestamp {}", "로그로 읽으려면 시각 필드와 메시지·수준 같은 이벤트 필드가 있어야 합니다. 자동으로 추가해 보세요."],
  ["The Windows file picker {}", "파일 고르기 창을 쓰지 못했습니다. 다시 시도하세요."],
  ["The Windows save dialog {}", "저장 창을 쓰지 못했습니다. 다시 시도하세요."],
  ["Chart images can only be saved as .png files.", "차트 이미지는 .png 파일로만 저장할 수 있습니다."],
  ["Windows ODBC could not be initialised on this computer.", "이 PC에서 Windows ODBC를 쓸 수 없습니다."],
  // 직접 만드는 카드
  ["A calculated value needs at least one {}", "계산 값에는 합계·건수·평균·최소·최대가 하나 이상 있어야 합니다."],
  ["The calculated value is too long.", "계산 값이 너무 깁니다. 나눠서 적으세요."],
  ["A minimum or a maximum needs a number field{}", "최소와 최대는 숫자 필드로만 계산할 수 있습니다."],
  ["Metric definition period needs a start and end date {}", "시작 날짜와 끝 날짜를 순서대로 적으세요."],
  ["The number of rows to keep must be a whole number of at least 1.", "남길 개수는 1 이상의 정수로 적으세요."],
  ["The percentage to keep must be more than 0 and at most 100.", "남길 비율은 0보다 크고 100 이하로 적으세요."],
  ["Keeping the top or bottom rows needs a grouping.", "큰 쪽·작은 쪽만 남기려면 나눌 기준이 있어야 합니다."],
  ["A number card shows one value; {}", "숫자 카드는 값 하나만 보입니다. 나눌 기준을 빼거나 다른 차트를 고르세요."],
  ["Each grouping must be different.", "나눌 기준이 겹칩니다. 서로 다른 기준을 고르세요."],
  ["A table can be joined only once.", "같은 테이블은 한 번만 이을 수 있습니다."],
  ["These tables cannot be read together; {}", "이 테이블들은 함께 읽을 수 없습니다. 같은 데이터베이스의 테이블이나 파일끼리만 이으세요."],
  ["The {} field is not in this data.", "이 데이터에 {} 필드가 없습니다. 다른 필드를 고르세요."],
  ["This data cannot be grouped by time here.", "이 데이터는 기간으로 나눌 수 없습니다."],
  ["A table in this card is not in the project.", "이 카드에 쓴 테이블이 프로젝트에 더는 없습니다."],
  // 저장 파일
  ["The saved copy is no longer available.", "그 사본이 더는 없습니다. 다른 사본을 고르세요."],
  ["The saved copy could not be opened.", "이 사본을 열지 못했습니다. 다른 사본을 고르세요."],
  ["The saved file could not be set aside. {}", "지금 저장 파일을 옮기지 못했습니다. 다른 프로그램이 쓰고 있을 수 있습니다. 잠시 뒤 다시 시도하세요."],
  ["The chart could not be drawn.", "차트를 그리지 못했습니다. 다시 시도하세요."],
  ["No chart to export.", "저장할 차트가 없습니다. 차트가 보이는 답에서 다시 시도하세요."],
  ["The chart image {}", "차트 이미지를 저장하지 못했습니다."],
  ["No {} is selected.", "선택한 프로젝트가 없습니다."],
  ["The requested {} no longer exists.", "그 사이 지워진 항목입니다."],
  ["The requested {} does not exist{}", "그 사이 지워진 항목입니다."],
  ["Unable to {} {}", "저장된 내용을 읽거나 쓰지 못했습니다. 다시 시도하고, 계속되면 AIDA를 다시 열어 보세요."],
  ["The workspace database is unavailable.", "저장된 내용을 읽거나 쓰지 못했습니다. AIDA를 다시 열어 보세요."],
  ["The desktop service did not respond.", "AIDA가 응답하지 않습니다. 다시 시도하고, 계속되면 AIDA를 다시 열어 보세요."],
];

const patterns = KOREAN.map(([english, korean]) => [
  new RegExp(`^${english.split("{}").map((part) => part.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("(.*?)")}$`, "s"), korean,
] as const);

/**
 * 바깥(데스크톱, 분석 엔진, 외부 라이브러리)에서 받은 오류. AIDA 화면이 직접 쓴 문장(그냥 문자열)과 타입으로 구분한다:
 * 한국어로 적혀 있어도 누가 썼는지는 글자로 알 수 없으므로, 받은 자리에서 담고 보일 때 언제나 화면의 문장으로 바꾼다.
 */
export class OutsideError {
  constructor(readonly text: string) {}
}

/** 화면이 던지는 오류. 문장을 화면이 이미 다 썼으므로(바꾼 문장 포함) 잡은 자리에서 그대로 보인다. */
export class WrittenError extends Error {}

/** 화면에 둘 오류: 화면이 쓴 문장, 또는 아직 바꾸지 않은 바깥 오류. */
export type ShownError = string | OutsideError;

/** 바깥에서 받은 글을 화면에 보일 문장으로. 한국어 화면에서 아는 문장은 할 일을 적은 한국어로, 모르는 문장은(한국어여도) 원문 없이 일반 안내로 보인다. */
export function errorSentence(outside: string, locale: AppLocale): string {
  const text = outside.trim();
  if (locale !== "ko" || !text) return text;
  for (const [pattern, korean] of patterns) {
    const match = pattern.exec(text);
    if (!match) continue;
    let next = 1;
    return korean.replace(/\{(\d?)\}/g, (_, index: string) => (match[index ? Number(index) : next++] ?? "").trim());
  }
  return "요청을 처리하지 못했습니다. 다시 시도하고, 계속되면 AIDA를 다시 열어 보세요.";
}

/** 화면이 쓴 문장은 그대로, 바깥 오류는 바꿔서 보인다. */
export function shownError(error: ShownError, locale: AppLocale): string {
  return typeof error === "string" ? error : errorSentence(error.text, locale);
}

/** 화면 언어. App이 채우고, 공용 컴포넌트가 오류 문장을 바꿀 때 쓴다. */
export const LocaleContext = createContext<AppLocale>("en");

export function useErrorSentence(): (outside: string) => string {
  const locale = useContext(LocaleContext);
  return (outside) => errorSentence(outside, locale);
}
