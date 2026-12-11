# shellcheck shell=bash
# Secret-store helpers. Source this file from zsh or bash.
#
# macOS: the login Keychain, via `security`.
# WSL:   Windows Credential Manager, via Windows PowerShell (powershell.exe)
#        and the Win32 Cred* API. Encrypted by Windows and unlocked by the
#        Windows login, so no keyring daemon or unlock prompt is needed.
# Linux: the freedesktop Secret Service (GNOME Keyring, KWallet), via
#        `secret-tool` from libsecret. It needs a running keyring daemon.
# Other: (headless servers) plain files under $KC_FILE_DIR, default
#        ~/.config/glance/secrets, as <service>.<account>. The dir is mode
#        700 and each file mode 600; lookups refuse looser permissions. Chosen
#        when nothing above matches, or with KC_BACKEND=file.
#
# The password goes through the clipboard rather than a prompt (with a hidden
# prompt on the terminal as a fallback when the clipboard is empty or `clip`
# is unavailable): the macOS
# `security` prompt truncates long passwords (~128-256 chars), while the
# clipboard is bounded only by ARG_MAX. Clipboard access uses a `clip` command
# or function when the shell has one (`clip` copies stdin, `clip -o` prints the
# clipboard); without it, kc-save asks on the terminal and kc-get fails.
#
# Usage:
#   kc-save <service> [account]     # copy password to clipboard first
#   kc-get  <service> [account]     # writes password back to clipboard
#   kc-rm   <service> [account]
#
# `account` defaults to $USER.

# Prints "security", "wincred", "secret-tool", or "file".
# KC_BACKEND overrides the choice.
_kc_backend() {
  if [ -n "${KC_BACKEND:-}" ]; then
    echo "$KC_BACKEND"
  elif command -v security >/dev/null 2>&1 && [ "$(uname -s)" = Darwin ]; then
    echo security
  elif _kc_is_wsl && command -v powershell.exe >/dev/null 2>&1; then
    echo wincred
  elif command -v secret-tool >/dev/null 2>&1; then
    echo secret-tool
  else
    echo file
  fi
}

_kc_file_dir() {
  printf '%s' "${KC_FILE_DIR:-$HOME/.config/glance/secrets}"
}

# Octal permission bits: GNU stat first, then BSD/macOS stat.
_kc_mode() {
  stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1" 2>/dev/null
}

_kc_is_wsl() {
  grep -qi microsoft /proc/version 2>/dev/null
}

_kc_require() {
  if [ -z "$(_kc_backend)" ]; then
    echo "$1: no secret store found (macOS Keychain, Windows Credential Manager under WSL, or secret-tool from libsecret on Linux)" >&2
    return 1
  fi
}

# WSL: Windows Credential Manager (DPAPI-encrypted, unlocked by the Windows
# login) via the Win32 Cred* API in Windows PowerShell. Entries are generic
# credentials named "kc:<service>:<account>".
#
# The request goes over stdin as four lines: op, target, user, base64 secret.
# The script itself is passed with -EncodedCommand, so no secret ever appears
# in a process's arguments. `get` prints the secret base64-encoded.
# shellcheck disable=SC2016  # PowerShell source: its $variables are not shell expansions
_KC_WINCRED_PS='
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class KcCred {
  [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
  struct CREDENTIAL {
    public int Flags; public int Type; public string TargetName; public string Comment;
    public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
    public int CredentialBlobSize; public IntPtr CredentialBlob; public int Persist;
    public int AttributeCount; public IntPtr Attributes; public string TargetAlias; public string UserName;
  }
  [DllImport("advapi32.dll", EntryPoint = "CredReadW", CharSet = CharSet.Unicode, SetLastError = true)]
  static extern bool CredRead(string target, int type, int flags, out IntPtr cred);
  [DllImport("advapi32.dll", EntryPoint = "CredWriteW", CharSet = CharSet.Unicode, SetLastError = true)]
  static extern bool CredWrite(ref CREDENTIAL cred, int flags);
  [DllImport("advapi32.dll", EntryPoint = "CredDeleteW", CharSet = CharSet.Unicode, SetLastError = true)]
  static extern bool CredDelete(string target, int type, int flags);
  [DllImport("advapi32.dll")]
  static extern void CredFree(IntPtr cred);
  public static string Read(string target) {
    IntPtr p;
    if (!CredRead(target, 1, 0, out p)) return null;
    try {
      CREDENTIAL c = (CREDENTIAL)Marshal.PtrToStructure(p, typeof(CREDENTIAL));
      return Marshal.PtrToStringUni(c.CredentialBlob, c.CredentialBlobSize / 2);
    } finally { CredFree(p); }
  }
  public static bool Write(string target, string user, string secret) {
    byte[] blob = Encoding.Unicode.GetBytes(secret);
    CREDENTIAL c = new CREDENTIAL();
    c.Type = 1; c.TargetName = target; c.UserName = user; c.Persist = 2;
    c.CredentialBlobSize = blob.Length;
    c.CredentialBlob = Marshal.AllocHGlobal(blob.Length);
    try {
      Marshal.Copy(blob, 0, c.CredentialBlob, blob.Length);
      return CredWrite(ref c, 0);
    } finally { Marshal.FreeHGlobal(c.CredentialBlob); }
  }
  public static bool Delete(string target) { return CredDelete(target, 1, 0); }
}
"@
$op = [Console]::In.ReadLine()
$target = [Console]::In.ReadLine()
$user = [Console]::In.ReadLine()
$b64 = [Console]::In.ReadLine()
switch ($op) {
  "get" {
    $s = [KcCred]::Read($target)
    if ($s -eq $null) { exit 1 }
    [Console]::Out.Write([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($s)))
  }
  "set" {
    $s = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64))
    if (-not [KcCred]::Write($target, $user, $s)) { exit 1 }
  }
  "rm" { if (-not [KcCred]::Delete($target)) { exit 1 } }
  default { exit 2 }
}
'

# _kc_wincred <get|set|rm> <service> <account>; for set, the secret is on stdin.
_kc_wincred() {
  local op="$1"
  local service="$2"
  local account="$3"
  local b64=""
  if [ "$op" = set ]; then
    b64="$(base64 | tr -d '\n')"
  fi
  local enc
  enc="$(printf '%s' "$_KC_WINCRED_PS" | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n')"
  # Start from a Windows path: powershell.exe warns about UNC working directories.
  printf '%s\n%s\n%s\n%s\n' "$op" "kc:$service:$account" "$account" "$b64" |
    (cd /mnt/c && powershell.exe -NoProfile -NonInteractive -EncodedCommand "$enc") |
    tr -d '\r'
}

# Prints the secret for <service> [account] to stdout, for launchers that need
# it at spawn time. Fails if there is no entry or it is empty.
_kc_lookup() {
  local service="$1"
  local account="${2:-$USER}"
  local pw
  local rc
  case "$(_kc_backend)" in
    security)
      pw="$(security find-generic-password -a "$account" -s "$service" -w 2>/dev/null)"
      rc=$?
      ;;
    wincred)
      pw="$(_kc_wincred get "$service" "$account" 2>/dev/null)"
      rc=$?
      if [ "$rc" -eq 0 ]; then
        pw="$(printf '%s' "$pw" | base64 -d)"
        rc=$?
      fi
      ;;
    secret-tool)
      pw="$(secret-tool lookup service "$service" account "$account" 2>/dev/null)"
      rc=$?
      ;;
    file)
      local dir f
      dir="$(_kc_file_dir)"
      f="$dir/$service.$account"
      if [ "$(_kc_mode "$dir")" != 700 ]; then
        echo "_kc_lookup: $dir must be mode 700" >&2
        return 1
      fi
      case "$(_kc_mode "$f")" in
        ?00) ;;
        *)
          echo "_kc_lookup: $f must not be group- or other-accessible" >&2
          return 1
          ;;
      esac
      pw="$(cat "$f" 2>/dev/null)"
      rc=$?
      ;;
    *)
      return 1
      ;;
  esac
  if [ "$rc" -ne 0 ] || [ -z "$pw" ]; then
    return 1
  fi
  printf '%s' "$pw"
}

kc-save() {
  local service="$1"
  local account="${2:-$USER}"
  if [ -z "$service" ]; then
    echo "Usage: kc-save <service> [account]" >&2
    echo "  Copy the password to the clipboard first, then run this." >&2
    return 1
  fi
  _kc_require kc-save || return 1
  local pw
  pw=""
  if type clip >/dev/null 2>&1; then
    pw="$(clip -o 2>/dev/null)"
  fi
  if [ -z "$pw" ] && [ -t 0 ]; then
    printf 'Password for %s (input hidden): ' "$service" >&2
    IFS= read -rs pw </dev/tty
    echo >&2
  fi
  if [ -z "$pw" ]; then
    echo "kc-save: clipboard is empty" >&2
    return 1
  fi
  local rc
  case "$(_kc_backend)" in
    security)
      security add-generic-password -a "$account" -s "$service" -w "$pw" -U
      rc=$?
      ;;
    wincred)
      printf '%s' "$pw" | _kc_wincred set "$service" "$account"
      rc=$?
      ;;
    secret-tool)
      printf '%s' "$pw" | secret-tool store --label="$service" service "$service" account "$account"
      rc=$?
      ;;
    file)
      local fdir
      fdir="$(_kc_file_dir)"
      (
        umask 077
        mkdir -p "$fdir" && chmod 700 "$fdir" &&
          printf '%s' "$pw" > "$fdir/$service.$account" &&
          chmod 600 "$fdir/$service.$account"
      )
      rc=$?
      ;;
  esac
  pw=""
  if [ "$rc" -eq 0 ]; then
    echo "Saved '$service' (account '$account') to the secret store."
  fi
  return "$rc"
}

kc-get() {
  local service="$1"
  local account="${2:-$USER}"
  if [ -z "$service" ]; then
    echo "Usage: kc-get <service> [account]" >&2
    return 1
  fi
  _kc_require kc-get || return 1
  local pw
  local rc
  pw="$(_kc_lookup "$service" "$account")"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "kc-get: no entry for service='$service' account='$account'" >&2
    return "$rc"
  fi
  printf '%s' "$pw" | clip
  pw=""
  echo "Copied '$service' (account '$account') password to clipboard."
}

kc-rm() {
  local service="$1"
  local account="${2:-$USER}"
  if [ -z "$service" ]; then
    echo "Usage: kc-rm <service> [account]" >&2
    return 1
  fi
  _kc_require kc-rm || return 1
  case "$(_kc_backend)" in
    security)
      security delete-generic-password -a "$account" -s "$service"
      ;;
    wincred)
      _kc_wincred rm "$service" "$account"
      ;;
    secret-tool)
      secret-tool clear service "$service" account "$account"
      ;;
    file)
      rm -f "$(_kc_file_dir)/$service.$account"
      ;;
  esac
}
