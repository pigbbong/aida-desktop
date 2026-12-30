//! 데이터베이스 비밀번호, LLM API key, ChatGPT 로그인 refresh token을 위한 Windows Credential Manager 경계.

use std::{ffi::c_void, mem::zeroed, ptr, sync::Mutex};

#[repr(C)]
struct WinFileTime {
    low: u32,
    high: u32,
}

#[repr(C)]
struct WinCredential {
    flags: u32,
    credential_type: u32,
    target_name: *mut u16,
    comment: *mut u16,
    last_written: WinFileTime,
    credential_blob_size: u32,
    credential_blob: *mut u8,
    persist: u32,
    attribute_count: u32,
    attributes: *mut c_void,
    target_alias: *mut u16,
    user_name: *mut u16,
}

#[link(name = "Advapi32")]
extern "system" {
    fn CredWriteW(credential: *const WinCredential, flags: u32) -> i32;
    fn CredReadW(target: *const u16, credential_type: u32, flags: u32, output: *mut *mut WinCredential) -> i32;
    fn CredDeleteW(target: *const u16, credential_type: u32, flags: u32) -> i32;
    fn CredFree(buffer: *mut c_void);
}

#[link(name = "Kernel32")]
extern "system" {
    fn GetLastError() -> u32;
}

const CRED_TYPE_GENERIC: u32 = 1;
const CRED_PERSIST_LOCAL_MACHINE: u32 = 2;
const ERROR_NOT_FOUND: u32 = 1168;

/// 한 프로세스의 동시 thread에서 Credential Manager를 호출하면 교체된 비밀의
/// 예전 값이 돌아오는 것이 관찰됐다. 모든 접근은 이 lock을 거친다.
static CREDENTIAL_STORE: Mutex<()> = Mutex::new(());

fn store_lock() -> std::sync::MutexGuard<'static, ()> {
    CREDENTIAL_STORE.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

/// credential 저장소에서 읽은 비밀. drop할 때 메모리를 지운다.
pub(crate) struct SecretText(String);

impl SecretText {
    pub(crate) fn expose(&self) -> &str {
        &self.0
    }
}

impl Drop for SecretText {
    fn drop(&mut self) {
        unsafe { self.0.as_mut_vec().fill(0) };
        self.0.clear();
    }
}

pub(crate) fn store_database_password(reference_id: &str, password: &str) -> Result<(), String> {
    if password.is_empty() || password.len() > 4096 {
        return Err("Database password must contain 1 to 4096 characters.".to_string());
    }
    write_secret(&credential_target(reference_id)?, password)
        .map_err(|_| "Windows Credential Manager could not save the database password.".to_string())
}

pub(crate) fn read_database_password(
    reference_id: &str,
) -> Result<crate::DirectDatabasePassword, String> {
    let secret = read_secret(&credential_target(reference_id)?)
        .ok_or_else(|| "The database password is unavailable in Windows Credential Manager.".to_string())?
        .map_err(|_| "The saved database password is invalid.".to_string())?;
    Ok(crate::DirectDatabasePassword::new(secret.expose().to_string()))
}

/// 연결 비밀번호. 항목이 없다는 것이 확인되면 `Ok(None)`, 읽지 못했으면 오류다(비밀을 지우기 전에 되돌릴 값을 확보할 때 쓴다).
pub(crate) fn database_password_if_present(reference_id: &str) -> Result<Option<crate::DirectDatabasePassword>, String> {
    let failed = || "Windows Credential Manager could not read the saved database credential.".to_string();
    match read_secret_checked(&credential_target(reference_id)?).map_err(|_| failed())? {
        None => Ok(None),
        Some(secret) => Ok(Some(crate::DirectDatabasePassword::new(secret.map_err(|_| failed())?.expose().to_string()))),
    }
}

pub(crate) fn delete_database_password(reference_id: &str) -> Result<(), String> {
    delete_secret(&credential_target(reference_id)?)
        .map_err(|_| "Windows Credential Manager could not remove the database password.".to_string())
}

/// 저장된 클라우드 계정 하나의 로그인 비밀(서비스 계정 키의 필요한 필드만, `cloud::read_service_account_key`).
/// 연결마다가 아니라 계정마다 하나다: 같은 계정을 쓰는 프로젝트들이 함께 쓴다(`cloud_account_repository`).
pub(crate) fn store_cloud_account_key(reference_id: &str, secret: &str) -> Result<(), String> {
    if secret.is_empty() || secret.len() > 2560 {
        return Err("The Google Cloud key is larger than Windows Credential Manager can hold.".to_string());
    }
    write_secret(&cloud_credential_target(reference_id)?, secret)
        .map_err(|_| "Windows Credential Manager could not save the Google Cloud key.".to_string())
}

pub(crate) fn read_cloud_account_key(reference_id: &str) -> Result<crate::DirectDatabasePassword, String> {
    let missing = || "The Google Cloud key of this account is unavailable in Windows Credential Manager. Replace the key in Settings > Cloud accounts.".to_string();
    let secret = read_secret(&cloud_credential_target(reference_id)?).ok_or_else(missing)?.map_err(|_| missing())?;
    Ok(crate::DirectDatabasePassword::new(secret.expose().to_string()))
}

/// 계정 키가 있는지. 항목이 없다는 것이 확인되면 `false`, 읽지 못했으면 오류다(있는 키를 다른 키로 덮어쓰지 않게).
pub(crate) fn cloud_account_key_present(reference_id: &str) -> Result<bool, String> {
    read_secret_checked(&cloud_credential_target(reference_id)?)
        .map(|entry| entry.is_some())
        .map_err(|_| "Windows Credential Manager could not read the Google Cloud key.".to_string())
}

pub(crate) fn delete_cloud_account_key(reference_id: &str) -> Result<(), String> {
    delete_secret(&cloud_credential_target(reference_id)?)
        .map_err(|_| "Windows Credential Manager could not remove the Google Cloud key.".to_string())
}

/// 애플리케이션 데이터 폴더 하나의 LLM API key(provider마다 다른 불투명한 참조 아래). `vendor`는 오류 문장의 회사 이름.
pub(crate) fn store_llm_api_key(reference_id: &str, api_key: &str, vendor: &str) -> Result<(), String> {
    write_secret(&llm_credential_target(reference_id)?, api_key)
        .map_err(|_| format!("Windows Credential Manager could not save the {vendor} API key."))
}

pub(crate) fn read_llm_api_key(reference_id: &str, vendor: &str) -> Result<SecretText, String> {
    read_secret(&llm_credential_target(reference_id)?)
        .ok_or_else(|| format!("The {vendor} API key is unavailable in Windows Credential Manager. Register it again in Settings."))?
        .map_err(|_| format!("The saved {vendor} API key is invalid. Register it again in Settings."))
}

pub(crate) fn delete_llm_api_key(reference_id: &str, vendor: &str) -> Result<(), String> {
    delete_secret(&llm_credential_target(reference_id)?)
        .map_err(|_| format!("Windows Credential Manager could not remove the {vendor} API key."))
}

/// Credential Manager 항목 하나에 담을 수 있는 비밀 바이트(CRED_MAX_CREDENTIAL_BLOB_SIZE 2,560)보다 작은 조각 크기.
const SECRET_PART_BYTES: usize = 2_000;
/// 조각으로 나눈 비밀의 최대 조각 수(refresh token은 sidecar가 8,192자로 제한한다).
const MAX_SECRET_PARTS: usize = 8;

/// ChatGPT 로그인의 refresh token(불투명한 참조 아래). 항목 하나에 담기지 않으면 조각으로 나눈다:
/// 첫 항목은 `parts:<개수>` 머리 줄 뒤에 첫 조각을, 나머지는 `<target>.<번호>`에 둔다.
/// 조각 하나라도 쓰지 못하면 그 참조의 조각을 모두 지운다(반쯤 쓴 token이 남지 않게). 호출부는 늘 새 참조에 쓴다
/// (`chatgpt_repository::replace_chatgpt_token`): 이전 로그인의 token과 섞이지 않는다.
pub(crate) fn store_chatgpt_refresh_token(reference_id: &str, token: &str) -> Result<(), String> {
    store_chatgpt_refresh_token_with(reference_id, token, write_secret)
}

fn store_chatgpt_refresh_token_with(reference_id: &str, token: &str, mut write: impl FnMut(&str, &str) -> Result<(), ()>) -> Result<(), String> {
    let failed = || "Windows Credential Manager could not save the ChatGPT sign-in.".to_string();
    let target = chatgpt_credential_target(reference_id)?;
    if token.is_empty() || !token.is_ascii() || token.len() > SECRET_PART_BYTES * MAX_SECRET_PARTS {
        return Err("The ChatGPT sign-in returned an unusable token.".to_string());
    }
    let parts: Vec<&str> = token.as_bytes().chunks(SECRET_PART_BYTES).map(|part| std::str::from_utf8(part).expect("ASCII")).collect();
    let mut head = format!("parts:{}\n{}", parts.len(), parts[0]);
    // 머리 항목을 마지막에 쓴다: 머리가 없으면 읽기는 실패하므로 조각만 남은 상태를 token으로 읽지 않는다.
    let mut stored = parts.iter().enumerate().skip(1).try_for_each(|(index, part)| write(&format!("{target}.{}", index + 1), part));
    if stored.is_ok() {
        stored = write(&target, &head);
    }
    unsafe { head.as_mut_vec().fill(0) };
    if stored.is_err() {
        let _ = delete_chatgpt_refresh_token(reference_id);
        return Err(failed());
    }
    // 예전에 더 길었던 token의 남은 조각을 지운다.
    for index in parts.len() + 1..=MAX_SECRET_PARTS {
        let _ = delete_secret(&format!("{target}.{index}"));
    }
    Ok(())
}

pub(crate) fn read_chatgpt_refresh_token(reference_id: &str) -> Result<SecretText, String> {
    let missing = || "The ChatGPT sign-in is unavailable in Windows Credential Manager. Sign in with ChatGPT again in Settings.".to_string();
    let target = chatgpt_credential_target(reference_id)?;
    let head = read_secret(&target).ok_or_else(missing)?.map_err(|_| missing())?;
    let (count, first) = head
        .expose()
        .split_once('\n')
        .and_then(|(count, first)| Some((count.strip_prefix("parts:")?.parse::<usize>().ok()?, first)))
        .filter(|(count, _)| (1..=MAX_SECRET_PARTS).contains(count))
        .ok_or_else(missing)?;
    let mut token = SecretText(first.to_string());
    for index in 2..=count {
        let part = read_secret(&format!("{target}.{index}")).ok_or_else(missing)?.map_err(|_| missing())?;
        token.0.push_str(part.expose());
    }
    Ok(token)
}

pub(crate) fn delete_chatgpt_refresh_token(reference_id: &str) -> Result<(), String> {
    let target = chatgpt_credential_target(reference_id)?;
    let mut failed = delete_secret(&target).is_err();
    for index in 2..=MAX_SECRET_PARTS {
        failed |= delete_secret(&format!("{target}.{index}")).is_err();
    }
    if failed {
        return Err("Windows Credential Manager could not remove the ChatGPT sign-in.".to_string());
    }
    Ok(())
}

fn write_secret(target: &str, secret: &str) -> Result<(), ()> {
    let _guard = store_lock();
    let mut target_wide = target.encode_utf16().chain(Some(0)).collect::<Vec<_>>();
    let mut secret_bytes = secret.as_bytes().to_vec();
    let credential = WinCredential {
        flags: 0,
        credential_type: CRED_TYPE_GENERIC,
        target_name: target_wide.as_mut_ptr(),
        comment: ptr::null_mut(),
        last_written: unsafe { zeroed() },
        credential_blob_size: secret_bytes.len() as u32,
        credential_blob: secret_bytes.as_mut_ptr(),
        persist: CRED_PERSIST_LOCAL_MACHINE,
        attribute_count: 0,
        attributes: ptr::null_mut(),
        target_alias: ptr::null_mut(),
        user_name: ptr::null_mut(),
    };
    let stored = unsafe { CredWriteW(&credential, 0) != 0 };
    secret_bytes.fill(0);
    target_wide.fill(0);
    if stored {
        Ok(())
    } else {
        Err(())
    }
}

/// 항목이 없으면 `None`, 저장된 바이트가 UTF-8이 아니면 `Some(Err)`. 읽기 실패는 없음과 같이 본다
/// (구분이 필요하면 `read_secret_checked`).
fn read_secret(target: &str) -> Option<Result<SecretText, ()>> {
    read_secret_checked(target).unwrap_or(None)
}

/// `read_secret`과 같되, 항목이 없다는 것이 확인된 경우(`ERROR_NOT_FOUND`)만 `Ok(None)`이고 다른 읽기 실패는 `Err`다.
/// 비밀을 지우거나 덮어쓸지 정하는 곳은 일시적인 읽기 실패를 "없음"으로 보면 안 된다.
fn read_secret_checked(target: &str) -> Result<Option<Result<SecretText, ()>>, ()> {
    let _guard = store_lock();
    let mut target_wide = target.encode_utf16().chain(Some(0)).collect::<Vec<_>>();
    let mut credential = ptr::null_mut();
    if unsafe { CredReadW(target_wide.as_ptr(), CRED_TYPE_GENERIC, 0, &mut credential) } == 0
        || credential.is_null()
    {
        let error = unsafe { GetLastError() };
        target_wide.fill(0);
        return if error == ERROR_NOT_FOUND { Ok(None) } else { Err(()) };
    }
    let entry = unsafe { &*credential };
    let mut bytes = if entry.credential_blob.is_null() || entry.credential_blob_size == 0 {
        Vec::new()
    } else {
        unsafe { std::slice::from_raw_parts(entry.credential_blob, entry.credential_blob_size as usize) }.to_vec()
    };
    unsafe { CredFree(credential.cast()) };
    target_wide.fill(0);
    let secret = std::str::from_utf8(&bytes).map(|text| SecretText(text.to_owned())).map_err(|_| ());
    bytes.fill(0);
    Ok(Some(secret))
}

fn delete_secret(target: &str) -> Result<(), ()> {
    let _guard = store_lock();
    let mut target_wide = target.encode_utf16().chain(Some(0)).collect::<Vec<_>>();
    let deleted = unsafe { CredDeleteW(target_wide.as_ptr(), CRED_TYPE_GENERIC, 0) } != 0;
    let error = if deleted { 0 } else { unsafe { GetLastError() } };
    target_wide.fill(0);
    if deleted || error == ERROR_NOT_FOUND {
        Ok(())
    } else {
        Err(())
    }
}

fn credential_target(reference_id: &str) -> Result<String, String> {
    if !is_reference(reference_id) {
        return Err("The database credential reference is invalid.".to_string());
    }
    Ok(format!("com.aida.workspace.database.{reference_id}"))
}

fn llm_credential_target(reference_id: &str) -> Result<String, String> {
    if !is_reference(reference_id) {
        return Err("The OpenAI credential reference is invalid.".to_string());
    }
    Ok(format!("com.aida.workspace.llm.openai.{reference_id}"))
}

fn chatgpt_credential_target(reference_id: &str) -> Result<String, String> {
    if !is_reference(reference_id) {
        return Err("The ChatGPT credential reference is invalid.".to_string());
    }
    Ok(format!("com.aida.workspace.llm.chatgpt.{reference_id}"))
}

fn cloud_credential_target(reference_id: &str) -> Result<String, String> {
    if !is_reference(reference_id) {
        return Err("The cloud account credential reference is invalid.".to_string());
    }
    Ok(format!("com.aida.workspace.cloud.{reference_id}"))
}

fn is_reference(reference_id: &str) -> bool {
    !reference_id.is_empty()
        && reference_id.len() <= 64
        && reference_id.bytes().all(|byte| byte.is_ascii_hexdigit() || byte == b'-')
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 항목 하나(2,560바이트)를 넘는 refresh token도 조각으로 저장하고 그대로 읽으며, 짧아지면 남은 조각을 지운다.
    #[test]
    fn a_long_chatgpt_refresh_token_survives_in_parts_and_is_removed_entirely() {
        let reference = uuid::Uuid::new_v4().to_string();
        let long: String = (0..5_100).map(|index| char::from(b'a' + (index % 26) as u8)).collect();
        store_chatgpt_refresh_token(&reference, &long).unwrap();
        assert_eq!(read_chatgpt_refresh_token(&reference).unwrap().expose(), long);
        let target = chatgpt_credential_target(&reference).unwrap();
        assert!(read_secret(&format!("{target}.3")).is_some(), "three parts");

        store_chatgpt_refresh_token(&reference, "rt-short-fixture-token-0001").unwrap();
        assert_eq!(read_chatgpt_refresh_token(&reference).unwrap().expose(), "rt-short-fixture-token-0001");
        assert!(read_secret(&format!("{target}.2")).is_none(), "the leftover parts of the longer token are gone");

        delete_chatgpt_refresh_token(&reference).unwrap();
        assert!(read_chatgpt_refresh_token(&reference).is_err());

        // 조각 쓰기가 중간에 실패하면 쓴 조각까지 지워 반쯤 쓴 token이 남지 않는다.
        let mut writes = 0;
        let failed = store_chatgpt_refresh_token_with(&reference, &long, |target, secret| {
            writes += 1;
            if writes == 2 { Err(()) } else { write_secret(target, secret) }
        });
        assert!(failed.is_err());
        assert!(read_secret(&format!("{target}.2")).is_none() && read_secret(&target).is_none(), "nothing is left behind");
        assert!(read_chatgpt_refresh_token(&reference).is_err());
        assert!(store_chatgpt_refresh_token(&reference, "").is_err());
        assert!(store_chatgpt_refresh_token("not a reference", "rt-short-fixture-token-0001").is_err());
    }
}
