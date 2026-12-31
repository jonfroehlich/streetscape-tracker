# Show one Windows notification, whose text scan.ps1 puts in $env:SCAN_NOTICE.
#
# Windows shows a desktop program's notification only under the identity of an app
# with a Start menu shortcut, so this uses Windows PowerShell's own. It needs
# Windows PowerShell 5.1, which can load these types with nothing installed. If
# Windows refuses, a message box is shown instead. It waits for a person, so
# scan.ps1 runs this file in a process of its own and closes it after an hour.

$ErrorActionPreference = 'Stop'
$title = 'Mapillary discovery scan'
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
try {
    $null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
    $kind = [Windows.UI.Notifications.ToastTemplateType]::ToastText02
    $xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($kind)
    $lines = $xml.GetElementsByTagName('text')
    $null = $lines.Item(0).AppendChild($xml.CreateTextNode($title))
    $null = $lines.Item(1).AppendChild($xml.CreateTextNode($env:SCAN_NOTICE))
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
}
catch {
    Add-Type -AssemblyName System.Windows.Forms
    $null = [System.Windows.Forms.MessageBox]::Show($env:SCAN_NOTICE, $title)
}
