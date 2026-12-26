Unicode true
RequestExecutionLevel user
ManifestDPIAware true
SetCompressor lzma
SetDatablockOptimize off

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "WinVer.nsh"
!include "x64.nsh"

!define PRODUCT "Расписание колледжа"
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\CollegeAutoSchedulePilot"

Name "${PRODUCT}"
OutFile "${OUTPUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\CollegeAutoSchedulePilot"
VIProductVersion "${PRODUCT_VERSION}"
VIAddVersionKey /LANG=0x0419 "ProductName" "${PRODUCT}"
VIAddVersionKey /LANG=0x0419 "FileDescription" "Установщик расписания колледжа"
VIAddVersionKey /LANG=0x0419 "FileVersion" "${PRODUCT_VERSION}"
VIAddVersionKey /LANG=0x0419 "LegalCopyright" "College Auto Schedule"

!insertmacro MUI_PAGE_WELCOME
Page components
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_TEXT "Открыть расписание"
!define MUI_FINISHPAGE_RUN_FUNCTION StartSchedule
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Russian"

!macro VerifyStopped
  IfFileExists "$INSTDIR\runtime\pythonw.exe" 0 verify_done
  ClearErrors
  FileOpen $0 "$INSTDIR\runtime\pythonw.exe" a
  IfErrors verify_busy
  FileClose $0
  Goto verify_done
  verify_busy:
    MessageBox MB_OK|MB_ICONEXCLAMATION "Откройте расписание через ярлык и нажмите «Закрыть программу». Затем повторите действие."
    Abort
  verify_done:
!macroend

Function .onInit
  ${IfNot} ${RunningX64}
  ${OrIfNot} ${AtLeastWin10}
    MessageBox MB_OK|MB_ICONSTOP "Требуется Windows 10 или 11 (x64)."
    Abort
  ${EndIf}
  SetShellVarContext current
  SetRegView 64
  !insertmacro VerifyStopped
FunctionEnd

Function un.onInit
  SetShellVarContext current
  SetRegView 64
  !insertmacro VerifyStopped
FunctionEnd

Function StartSchedule
  Exec '"$INSTDIR\runtime\pythonw.exe" -m rasp.pilot_desktop'
FunctionEnd

Section "${PRODUCT}" Core
  SectionIn RO
  SetOutPath "$INSTDIR\runtime"
  File /r "${PAYLOAD_DIR}/*"
  CreateShortcut "$SMPROGRAMS\Расписание колледжа.lnk" "$INSTDIR\runtime\pythonw.exe" "-m rasp.pilot_desktop"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "${PRODUCT}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${PRODUCT_VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\runtime\pythonw.exe"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
SectionEnd

Section /o "Ярлык на рабочем столе" DesktopShortcut
  CreateShortcut "$DESKTOP\Расписание колледжа.lnk" "$INSTDIR\runtime\pythonw.exe" "-m rasp.pilot_desktop"
SectionEnd

Section Uninstall
  Delete "$SMPROGRAMS\Расписание колледжа.lnk"
  Delete "$DESKTOP\Расписание колледжа.lnk"
  RMDir /r "$INSTDIR\runtime"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${UNINSTALL_KEY}"
SectionEnd
