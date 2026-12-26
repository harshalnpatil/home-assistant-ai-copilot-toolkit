# Check smart home apps on an Android phone

Use this optional workflow when a Home Assistant trace leaves a question
that only Alexa, Google Home or a device vendor's app can answer. For example,
Home Assistant may see an Echo while an Alexa routine targets another speaker.
The phone and computer are setup tools. Test that the automation works after
the debugging session ends.

## Agree on access

Check the integration and trace first. Identify the missing fact. Agree on
the app, home, account, device, permitted actions and end time. Start with
inspection. Get explicit permission for edits and live tests. Android Debug
Bridge (ADB) grants broad access. Use one operator and stop at the agreed
time even if the connection still works.

The owner handles unlocking, sign-in and security prompts privately with
mirroring off. If policy blocks debugging, use owner-guided inspection.
Never bypass a protected screen or weaken device protections.

## Connect on trusted local Wi-Fi

Use current [Android Platform Tools](https://developer.android.com/tools/releases/platform-tools)
and [scrcpy](https://github.com/Genymobile/scrcpy) on a trusted computer.
On Android 11 or later, connect both devices to the same trusted Wi-Fi.
Open Developer options and enable Wireless debugging. Menu names vary.
Replace the uppercase placeholders below.

For a new workstation, select **Pair device with pairing code**. Run
`adb pair PHONE_IP:PAIRING_PORT` and have the owner enter the code at
the local prompt. Keep it out of chat, command arguments and logs.

Return to the main Wireless debugging screen for the **IP address and port**
used to connect. The connection port can change and differs from the pairing
port. Skip the connect command if the correct phone is already connected.

~~~text
adb devices -l
adb connect PHONE_IP:CONNECTION_PORT
adb devices -l
~~~

Confirm the target with the owner. Require status `device` and use the exact
serial from the listing. Stop on ambiguous, offline or unauthorized targets.
If disconnected, check the time window, current port and Wi-Fi first.
An existing pairing does not renew permission.

## Inspect and verify

Start a view-only mirror without audio. The owner navigates on the phone.

~~~text
scrcpy --serial=SERIAL --no-control --no-audio
~~~

These flags limit the viewer only. ADB retains broad access. For explicitly
approved remote operation, close the viewer and use
`scrcpy --serial=SERIAL --no-audio` within scope. Check the screen after
each action. Never replay a tap blindly. Avoid screenshots, recordings,
notification contents and raw app dumps.

| App | Inspect | Independent check |
| --- | --- | --- |
| Alexa | Routine trigger, enabled state and selected Echo | Check the HA event and separately confirm which Echo spoke. |
| Google Home | Selected home, room and linked device | Compare one authorized action with the corresponding HA entity change. |
| Vendor app | Device identity, schedule and override | Compare the next expected transition with the HA trace. |

Before an approved edit, note the previous setting and how to restore it.
Change one thing, reopen the screen and read it back. If a save times out,
check the result before retrying. Follow the agreed rollback if the test
fails and verify it. For voice questions, test yes, no and silence separately.
Record only a sanitized outcome and what remains unverified.

## End access

Close the mirror. For a manual TCP connection, run
`adb disconnect PHONE_IP:CONNECTION_PORT` for that endpoint only.
Have the owner turn off Wireless debugging and select **Forget** for a
temporary workstation under paired devices. Disconnecting alone leaves
pairing in place. Restore temporary display settings. Run `adb devices -l`
again and confirm the target is gone. Keep phone addresses, serials,
account names and private evidence out of the repository.

See [Android's wireless debugging instructions](https://developer.android.com/tools/adb#wireless).
