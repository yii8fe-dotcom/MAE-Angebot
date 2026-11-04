Unicode True
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
Name "MAE Agent"
OutFile "${OUTPUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\MAE-Agent"
InstallDirRegKey HKCU "Software\MAE-Agent" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
CRCCheck force
BrandingText "MAE Agent · Technischer Angebotsvergleich"
Icon "${APP_ICON}"
UninstallIcon "${APP_ICON}"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\MAE-Agent.exe"
!define MUI_FINISHPAGE_RUN_TEXT "MAE Agent starten"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "German"

Var OldInstallDir
Var CheckedDirectory
Var PreflightError

!macro InstallFailure Message
  MessageBox MB_OK|MB_ICONSTOP "${Message}" /SD IDOK
  SetErrorLevel 2
  Abort
!macroend

; NSIS GetFullPathName may clear its output for a directory that does not yet
; exist. Windows' lexical normalization supports a newly chosen update target.
!macro AbsoluteDirectory Output Input
  System::Call 'kernel32::GetFullPathNameW(w "${Input}", i ${NSIS_MAX_STRLEN}, w .r9, p 0) i.r8'
  ${If} $8 == 0
  ${OrIf} $8 >= ${NSIS_MAX_STRLEN}
    !insertmacro InstallFailure "Der Programmordner kann nicht sicher aufgelöst werden. Bitte einen gültigen absoluten Pfad wählen."
  ${EndIf}
  StrCpy ${Output} $9
!macroend

; Missing files are harmless; a known file that remains is a failed uninstall.
; Nonempty directory removal is deliberately not an error: user files survive.
!macro DeleteOwnedFile Path
!ifdef MAE_CHECK_NEW_FILES
  IfFileExists "${Path}" unexpected_remaining_file
!else
  Delete "${Path}"
  IfFileExists "${Path}" 0 +3
    SetErrorLevel 2
    Abort "Eine Programmdatei ist gesperrt und konnte nicht entfernt werden."
!endif
!macroend

!macro CheckRunning
  System::Call 'kernel32::OpenMutexW(i 0x100000, i 0, w "Local\MAE-Agent-Desktop") p.r0'
  ${If} $0 != 0
    System::Call 'kernel32::CloseHandle(p r0)'
    MessageBox MB_OK|MB_ICONINFORMATION "Bitte MAE Agent zuerst über die Schaltfläche Anwendung beenden schließen." /SD IDOK
    SetErrorLevel 2
    Abort
  ${EndIf}
!macroend

Function .onInit
  !insertmacro CheckRunning
FunctionEnd

Function un.onInit
  !insertmacro CheckRunning
FunctionEnd

; Reject roots and either profile, including their parents/children. No cleanup
; ever uses recursive deletion of a selected directory.
!macro RejectProfileOverlap Profile
  !insertmacro AbsoluteDirectory $1 "${Profile}\"
  StrLen $2 $1
  StrCpy $3 $0 $2
  StrCmp $3 $1 invalid_directory
  StrLen $2 $0
  StrCpy $3 $1 $2
  StrCmp $3 $0 invalid_directory
!macroend

Function ValidateDirectory
  !insertmacro AbsoluteDirectory $0 "$CheckedDirectory\"
  System::Call 'kernel32::GetFileAttributesW(w r0) i.r1'
  IntCmp $1 -1 directory_not_created
  IntOp $2 $1 & 0x400
  IntCmp $2 0 directory_not_created invalid_directory invalid_directory
directory_not_created:
  ${GetRoot} "$0" $1
  !insertmacro AbsoluteDirectory $1 "$1\"
  StrCmp $0 $1 invalid_directory
  !insertmacro RejectProfileOverlap "$LOCALAPPDATA\MAE-Agent"
  !insertmacro RejectProfileOverlap "$LOCALAPPDATA\MEA-Agent"
  Return
invalid_directory:
  !insertmacro InstallFailure "Dieser Ordner ist als Programmverzeichnis ungeeignet. Datenordner und Laufwerkswurzeln werden nicht verändert."
FunctionEnd

; Preflight the old tree before invoking even a legacy uninstaller, which may
; ignore Delete failures. Opening DELETE access does not remove/read a file.
; Fail conservatively on locked files or directory links instead of traversing
; links to unrelated data. All enumeration handles are closed before returning.
Function CheckReplaceableDirectory
  Exch $0
  Push $1
  Push $2
  Push $3
  Push $4
  System::Call 'kernel32::GetFileAttributesW(w r0) i.r3'
  IntOp $4 $3 & 0x400
  IntCmp $4 0 enumerate_old_directory
  StrCpy $PreflightError "Ein verknüpfter oder nicht vollständig lokaler Installationsordner verhindert das Update."
  Goto preflight_done
enumerate_old_directory:
  ClearErrors
  FindFirst $1 $2 "$0\*"
  IfErrors preflight_unreadable
preflight_next:
  StrCmp $2 "" preflight_close
  StrCmp $2 "." preflight_continue
  StrCmp $2 ".." preflight_continue
  System::Call 'kernel32::GetFileAttributesW(w "$0\$2") i.r3'
  IntCmp $3 -1 preflight_failed
  IntOp $4 $3 & 0x10
  IntCmp $4 0 preflight_file
  Push "$0\$2"
  Call CheckReplaceableDirectory
  StrCmp $PreflightError "" preflight_continue preflight_close
preflight_file:
  IntOp $4 $3 & 1
  IntCmp $4 0 0 preflight_failed preflight_failed
  System::Call 'kernel32::CreateFileW(w "$0\$2", i 0x10000, i 7, p 0, i 3, i 0x200000, p 0) p.r3'
  IntPtrCmp $3 -1 preflight_failed
  System::Call 'kernel32::CloseHandle(p r3)'
  Goto preflight_continue
preflight_failed:
  StrCpy $PreflightError "Eine Datei der bisherigen Installation ist gesperrt oder nicht zugänglich. Bitte verwendende Programme schließen und das Setup erneut starten."
  Goto preflight_close
preflight_continue:
  ClearErrors
  FindNext $1 $2
  IfErrors preflight_close preflight_next
preflight_close:
  FindClose $1
  Goto preflight_done
preflight_unreadable:
  StrCpy $PreflightError "Die bisherige Installation kann nicht vollständig geprüft werden. Bitte Zugriffsrechte prüfen und das Setup erneut starten."
preflight_done:
  Pop $4
  Pop $3
  Pop $2
  Pop $1
  Pop $0
FunctionEnd

Function PrepareUpdate
  !insertmacro AbsoluteDirectory $INSTDIR "$INSTDIR"
  StrCpy $CheckedDirectory $INSTDIR
  Call ValidateDirectory
  ReadRegStr $OldInstallDir HKCU "Software\MAE-Agent" "InstallDir"
  StrCmp $OldInstallDir "" check_new_directory
  !insertmacro AbsoluteDirectory $OldInstallDir "$OldInstallDir"
  StrCpy $CheckedDirectory $OldInstallDir
  Call ValidateDirectory
  ReadRegStr $0 HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent" "UninstallString"
  StrCmp $0 '$\"$OldInstallDir\Uninstall.exe$\"' 0 invalid_previous_install
  IfFileExists "$OldInstallDir\Uninstall.exe" 0 invalid_previous_install
  StrCmp $INSTDIR $OldInstallDir check_destination_access
  ; An update may select another directory, but not a child of the old tree.
  StrCpy $0 "$OldInstallDir\"
  StrLen $1 $0
  StrCpy $2 "$INSTDIR\" $1
  StrCmp $0 $2 invalid_previous_install
check_new_directory:
  ; Do not merge an unregistered/portable installation or arbitrary user folder.
  ; Create the empty destination first: an enumeration error must not be
  ; mistaken for an empty existing directory that merely denies listing.
  ClearErrors
  CreateDirectory "$INSTDIR"
  IfErrors destination_unavailable
  StrCpy $1 ""
  ClearErrors
  FindFirst $0 $1 "$INSTDIR\*"
  IfErrors destination_unavailable
new_directory_entry:
  StrCmp $1 "" new_directory_empty
  StrCmp $1 "." new_directory_next
  StrCmp $1 ".." new_directory_next
  FindClose $0
  !insertmacro InstallFailure "Der neue Zielordner ist nicht leer und gehört nicht zur registrierten Installation. Bitte einen neuen, leeren Programmordner wählen."
new_directory_next:
  FindNext $0 $1
  Goto new_directory_entry
new_directory_empty:
  FindClose $0
check_destination_access:
  ClearErrors
  CreateDirectory "$INSTDIR"
  IfErrors destination_unavailable
  GetTempFileName $0 "$INSTDIR"
  IfErrors destination_unavailable
  Delete "$0"
  IfErrors destination_unavailable
  StrCmp $OldInstallDir "" update_prepared
  StrCpy $PreflightError ""
  Push "$OldInstallDir"
  Call CheckReplaceableDirectory
  StrCmp $PreflightError "" 0 preflight_unavailable
update_prepared:
  Return
invalid_previous_install:
  !insertmacro InstallFailure "Die bisherige Installation kann nicht sicher zugeordnet werden oder ihr Deinstaller fehlt. Bitte die bisherige Installation reparieren; ihre Dateien werden nicht überschrieben."
destination_unavailable:
  !insertmacro InstallFailure "Der Zielordner ist nicht beschreibbar. Die bisherige Installation wurde nicht entfernt."
preflight_unavailable:
  !insertmacro InstallFailure "$PreflightError"
FunctionEnd

Section "MAE Agent" SecApp
  SetShellVarContext current
  ; Finish extraction/CRC and the offline package check before removing anything.
  InitPluginsDir
  SetOutPath "$PLUGINSDIR\payload"
  ClearErrors
  File /r "${PACKAGE_DIR}\*"
  IfErrors invalid_payload
  SetOutPath "$PLUGINSDIR\payload\_internal\licenses"
  File /oname=NSIS-LICENSE.txt "${NSISDIR}\COPYING"
  IfErrors invalid_payload
  WriteUninstaller "$PLUGINSDIR\payload\Uninstall.exe"
  IfErrors invalid_payload
  ClearErrors
  ExecWait '$\"$PLUGINSDIR\payload\MAE-Agent.exe$\" --self-test --result $\"$PLUGINSDIR\payload-self-test.json$\"' $0
  IfErrors invalid_payload
  IntCmp $0 0 0 invalid_payload invalid_payload
  IfFileExists "$PLUGINSDIR\payload-self-test.json" 0 invalid_payload
  Call PrepareUpdate
  !insertmacro CheckRunning
  StrCmp $OldInstallDir "" copy_new_payload
  ; Run a copy, wait for the actual uninstaller, and keep its original target.
  ClearErrors
  CopyFiles /SILENT "$OldInstallDir\Uninstall.exe" "$PLUGINSDIR\OldUninstall.exe"
  IfErrors previous_uninstall_failed
  ExecWait '$\"$PLUGINSDIR\OldUninstall.exe$\" /S _?=$OldInstallDir' $0
  IfErrors previous_uninstall_failed
  IntCmp $0 0 0 previous_uninstall_failed previous_uninstall_failed
  IfFileExists "$OldInstallDir\MAE-Agent.exe" previous_uninstall_failed
  ReadRegStr $0 HKCU "Software\MAE-Agent" "InstallDir"
  StrCmp $0 "" copy_new_payload previous_uninstall_failed
copy_new_payload:
  ; Remaining user files must not be overwritten by newly introduced payload
  ; names. Reuse the exact generated file list, without its directory removals.
  !define MAE_CHECK_NEW_FILES
  !include "${UNINSTALL_FILES}"
  !insertmacro DeleteOwnedFile "$INSTDIR\_internal\licenses\NSIS-LICENSE.txt"
  !insertmacro DeleteOwnedFile "$INSTDIR\Uninstall.exe"
  !undef MAE_CHECK_NEW_FILES
  ClearErrors
  CreateDirectory "$INSTDIR"
  ; Keep a usable registered cleanup path even if copying the remaining new
  ; payload fails. The next setup can remove that known partial installation.
  CopyFiles /SILENT "$PLUGINSDIR\payload\Uninstall.exe" "$INSTDIR\Uninstall.exe"
  IfErrors new_copy_failed
  WriteRegStr HKCU "Software\MAE-Agent" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
  IfErrors new_copy_failed
  CopyFiles /SILENT "$PLUGINSDIR\payload\*" "$INSTDIR"
  IfErrors new_copy_failed
  SetOutPath "$INSTDIR"
  CreateDirectory "$SMPROGRAMS\MAE Agent"
  CreateShortcut "$SMPROGRAMS\MAE Agent\MAE Agent.lnk" "$INSTDIR\MAE-Agent.exe"
  CreateShortcut "$SMPROGRAMS\MAE Agent\Deinstallieren.lnk" "$INSTDIR\Uninstall.exe"
  CreateShortcut "$DESKTOP\MAE Agent.lnk" "$INSTDIR\MAE-Agent.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent" "DisplayName" "MAE Agent"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent" "DisplayIcon" "$INSTDIR\MAE-Agent.exe"
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent" "NoRepair" 1
  Goto install_done
invalid_payload:
  !insertmacro InstallFailure "Das neue Programmpaket konnte nicht vollständig entpackt oder geprüft werden. Die bisherige Installation bleibt erhalten."
previous_uninstall_failed:
  !insertmacro InstallFailure "Die bisherige Installation konnte nicht vollständig entfernt werden. Das neue Paket wird nicht darüberkopiert. Bitte das Setup nach Behebung des Problems erneut starten."
unexpected_remaining_file:
  !insertmacro InstallFailure "Im Zielordner liegen verbliebene Dateien mit Namen des neuen Programmpakets. Sie werden nicht überschrieben. Bitte einen neuen, leeren Installationsordner wählen."
new_copy_failed:
  !insertmacro InstallFailure "Das neue Paket konnte nicht vollständig kopiert werden. Bitte freien Speicher und Schreibrechte prüfen und das Setup erneut starten. Ihre Projektdaten bleiben erhalten."
install_done:
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  ; Generated explicit file list: never recursively delete a user-selected directory.
  !insertmacro DeleteOwnedFile "$INSTDIR\_internal\licenses\NSIS-LICENSE.txt"
  !include "${UNINSTALL_FILES}"
  !insertmacro DeleteOwnedFile "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  Delete "$SMPROGRAMS\MAE Agent\MAE Agent.lnk"
  Delete "$SMPROGRAMS\MAE Agent\Deinstallieren.lnk"
  RMDir "$SMPROGRAMS\MAE Agent"
  Delete "$DESKTOP\MAE Agent.lnk"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\MAE-Agent"
  DeleteRegKey HKCU "Software\MAE-Agent"
  ; %LOCALAPPDATA%\MAE-Agent holds projects and encrypted settings and is preserved.
SectionEnd
