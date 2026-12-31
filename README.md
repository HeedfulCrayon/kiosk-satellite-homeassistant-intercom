# Kiosk Satellite HomeAssistant Intercom

Turn your phone into an intercom for your [Kiosk Satellite](https://github.com/jxlarrea/kiosk-satellite) devices. From the Home Assistant Companion app, you can call a kiosk, receive a call from one, and talk with someone in another room.

The integration adds a virtual phone to your Kiosk Satellite intercom and creates a **Phone Intercom** dashboard in Home Assistant. You can add more than one phone, so different people in your household can have their own intercom view.

> **Early preview:** This integration is experimental. It has been tested with simulated kiosks and browser audio, but calls, sound, discovery, and notifications still need testing on real phones and kiosks.

## What you can do

- **Call a kiosk** from the Phone Intercom dashboard and answer voice or video calls from a kiosk on your phone.
- **Get a notification** when a kiosk calls, with options to open the dashboard or decline.
- **Talk your way:** hold the talk button while speaking, or switch to hands-free conversation.
- **Add multiple phones.** Each phone has its own name, notifications, and dashboard view.
- **See available kiosks** and open their management pages from the virtual phone's overview.
- **Ring from a doorbell or gate** using a go2rtc audio stream and Home Assistant sensors, without setting up a Companion app account for the doorbell itself.

![Phone Intercom dashboard showing a kitchen kiosk ready to call](docs/images/phone-intercom-dashboard.jpg)

*The Phone Intercom dashboard in a test Home Assistant instance. Kitchen is a simulated kiosk.*

## What you'll need

- Home Assistant 2026.11.0 or newer.
- One or more devices running [Kiosk Satellite](https://github.com/jxlarrea/kiosk-satellite), with its intercom enabled.
- An iPhone or Android phone with the [Home Assistant Companion app](https://companion.home-assistant.io/docs/getting_started/) signed in to the same Home Assistant instance where you're installing the intercom. Use the account of the person who will use the intercom on that phone, and allow notifications in the phone's system settings. Signing in through a browser alone does not register the phone for notifications.
- An enabled `notify.*` entity for that phone from Home Assistant's [Mobile App integration](https://www.home-assistant.io/integrations/mobile_app/), with a corresponding `notify.mobile_app_*` action. The notification entity is required even if you only plan to place outgoing calls.
- A shared intercom key of at least 16 characters, configured on every participating kiosk.
- An enabled LAN interface on Home Assistant with an IPv4 address that your kiosks can reach.

**Privacy:** Enable **Encrypt intercom communications** in the integration and **Encrypt communications** on every participating kiosk to protect kiosk signaling, audio, and video with TLS. Like Kiosk Satellite, peers accept self-signed certificates without verifying their identity; the shared intercom key authenticates call requests, but TLS does not protect against an active network attacker impersonating a peer. Discovery is unencrypted. The connection between your phone and Home Assistant uses your Home Assistant connection settings.

## Get started

1. In Home Assistant, open **Settings → Marketplace → Add from link** and enter `HeedfulCrayon/kiosk-satellite-homeassistant-intercom`. Connect GitHub if prompted, then install the integration. Alternatively, install the `kiosk_phone_intercom` integration folder in Home Assistant's `custom_components` folder and restart Home Assistant.
2. On each kiosk, turn on **Remote Administration**, **Find other kiosks**, and **Intercom**. Set the same intercom key on each one. Set **Encrypt communications** the same way on every kiosk and the phone integration.
3. In Home Assistant, open **Settings → Devices & services → Add integration**, search for **Kiosk Satellite HomeAssistant Intercom**, and choose **Phone intercom**.
4. Set **Authorized Home Assistant user** to the account that will use the intercom on this phone. Separately, set **Companion app notification entity** to the phone's Mobile App `notify.*` entity. Choosing a user doesn't register a phone or filter the notification list by account. [If the notification list is empty, check the phone's registration first.](#companion-app-notification-entity-is-missing)
   Enter the intercom key and a name for the phone. If Home Assistant offers a network choice, select the one your kiosks can reach.
5. On the phone device in Home Assistant, set **Encrypt intercom communications** to match your kiosks. It is off by default.
6. Open the new **Phone Intercom** dashboard in the Companion app. When your kiosks appear, select **Call** next to one and allow microphone access when asked. You can also call the phone from a kiosk and open the dashboard from the notification.

To add another phone, add the integration again and choose that phone's user, notification entity, and name. Use the suggested connection settings for each phone. The integration adds a new view to the shared dashboard, with its tab shown to the selected user.

If you are updating from an earlier version, your saved settings and dashboard edits are kept. Existing dashboards are not deleted.

Removing a phone from **Settings → Devices & services** also removes its original, unedited view. After the last phone is removed, the integration can delete the empty dashboard it created. It keeps edited views, custom dashboard content, and older dashboards whose ownership it cannot verify.

To change encryption later, use the phone device’s **Encrypt intercom communications** switch in Home Assistant. Changing the setting reloads the phone integration and ends its active call. Encrypted calls use an additional automatically assigned TCP port on Home Assistant; kiosks must be able to reach it. The integration generates a temporary self-signed certificate when it starts.

## Add a go2rtc doorbell or gate intercom

Add the integration again and choose **Go2rtc intercom (doorbell or gate)**. This entry makes outgoing audio calls only; it does not create a phone dashboard or require a Companion app to be registered. Phones you select as recipients still use their existing Phone Intercom entries.

1. Enter the go2rtc RTSP restream URL (for example, `rtsp://192.168.1.10:8554/front_door_twoway`). Use a private IPv4 address and an RTSP restream without credentials. The stream needs a microphone audio track and a go2rtc RTSP PCMA or PCMU speaker backchannel. FFmpeg must be available to the Home Assistant process, not just installed on a separate Frigate host.
2. Choose a **Call button binary sensor** that goes from `off` to `on` for each press, then resets to `off`. You can expose a vendor button event through a template binary sensor if necessary.
3. Optionally choose a **Door or lock sensor that ends the call**. An `off` → `on` binary sensor or a `locked`/`unlocking` → `unlocked` lock stops ringing or hangs up an active call. Use a template binary sensor if your device reports open/unlocked as `off`. The integration does not open the door, operate the lock, or treat a restored `on`/`unlocked` state as a new event.
4. Choose **Devices to ring**. If a kiosk isn't listed, make sure it is online with discovery and intercom enabled, then reopen setup, or enter its intercom ID. Set the same shared key and encryption mode used by the recipients. On HA, allow recipients to reach the automatically assigned TCP listener port.

The first device to answer takes the call, and the other rings stop. The RTSP audio connections open only after a recipient answers and close when the call ends. If a kiosk is set to answer automatically, it can be that first recipient. Keep any always-on Frigate recording or live-view stream separate from the talkback stream and with its speaker backchannel disabled; some doorbells suppress button presses while talkback is open. Kiosk/phone TLS settings do not encrypt the RTSP leg, so keep that leg on a trusted local network. Use **Reconfigure** on the go2rtc entry to change its sensors or recipients.

## Using the intercom

When you call a kiosk, the phone shows whether someone needs to answer there or the kiosk will answer automatically after its countdown. **No answer** means the kiosk did not pick up. **Unable to connect audio** means it answered but the audio connection failed.

When a kiosk calls, open the Phone Intercom dashboard to answer or decline.

![Incoming call from the Kitchen kiosk with Answer and Decline buttons](docs/images/phone-intercom-incoming-call.jpg)

Keep the Companion app open to the intercom view and your phone unlocked while you talk. In push-to-talk mode, hold **Hold to talk** while speaking and release it to listen. You can switch to hands-free during a call. The kiosk may have its own talk setting, so the person at the kiosk may also need to hold a button to speak.

![Connected call with the Kitchen kiosk showing talk, hands-free, and hang-up controls](docs/images/phone-intercom-call-in-progress.jpg)

*These screenshots show a simulated Kitchen kiosk in a test Home Assistant instance.*

From a kiosk's device menu, select the virtual phone to open its overview. You can use the device menu there to return to a discovered kiosk or open the Phone Intercom dashboard.

### Video calls

Choose **Video call** next to a compatible kiosk to request video. The phone doesn't start its camera until the kiosk answers; allow camera access if you want the kiosk to see you. When you **Answer** a video call from a kiosk, its picture appears after you answer; your own camera stays off until you choose **Turn camera on**. You can turn your camera off at any time without hanging up or stopping the other picture.

Enable **Video calls** on the kiosk. It can show your video with its own camera disabled, but it needs **Enable camera** to send a picture. On the phone, use a secure Home Assistant dashboard origin (normally HTTPS) and a browser or Companion WebView that supports H.264 WebCodecs. Use **Call** if video isn’t offered. Camera permission or video connection failures don’t end the voice call. Video stays in the foreground call; the integration doesn’t record it or attach it to notifications. Announcements remain audio-only.

Video has been verified with a simulated kiosk and Chromium, not on physical iOS or Android Companion apps yet.

### Do not disturb

Open the phone's device in **Settings → Devices & services** and turn on **Do not disturb** to block new incoming calls and their notifications. An announcement sent from another phone in this integration is still accepted, but it is not played live; the audio is saved under **Saved announcements** for playback later, with the usual text notification. A kiosk's own **Announce to all** skips Do-not-disturb peers, so a kiosk-originated announcement is not delivered to a phone on Do not disturb at all. You can still call a kiosk, and a call that is already ringing or connected continues. Each phone remembers its setting when Home Assistant restarts. To schedule quiet hours, use the switch in a Home Assistant automation. An announcement that is already playing continues, the same way a connected call does.

The everyday switches — **Do not disturb** and **Audible announcements** — can be changed by the phone's assigned user, an administrator, or a Home Assistant automation (automations carry no user, so quiet-hours schedules work). The configuration entities — intercom encryption, the notification channel/vibration/persistent-notification settings, and the speech-to-text select — require an authenticated administrator; automations and non-admin users cannot change them.

### Announcements

On the **Phone intercom** card, tap **Announce to all** to start a live, one-way announcement to available intercom devices. Once connected, press and hold **Hold to talk** to speak, release to mute, and tap **End announcement** when done. Busy or offline devices are skipped, as are kiosks on Do not disturb. A phone from this integration on Do not disturb still receives the announcement and saves the audio for later playback instead of playing it live. Keep the dashboard open and allow microphone access when prompted.

**Announce to all** on a kiosk includes this phone when the phone is idle and not on Do not disturb: the kiosk sender skips Do-not-disturb peers, so it does not deliver (or save) the announcement on a Do-not-disturb phone. Only an announcement started from a phone in this integration reaches a Do-not-disturb phone, where it is saved for later playback. Otherwise the phone plays the audio as it arrives and shows who is speaking. **Dismiss** leaves the announcement. **Reply** calls that kiosk back as a normal call. Nothing said on the phone is sent into the announcement.

Use the phone's **Audible announcements** switch to choose how it receives the next broadcast. **On** plays the original audio on the open Phone Intercom dashboard without sending a duplicate push notification. Tap **Enable announcement audio** on the card if your browser blocks automatic playback. **Off** sends one text notification to the Companion app instead of playing live audio. Both modes keep up to five recordings under **Saved announcements** until the phone integration reloads. Use **Play** to replay a recording, or **Delete** and **Delete permanently** to remove it and its transcript without affecting other recordings. Audible announcements are not background playback when the dashboard is closed.

Choose a **Speech-to-text entity** (such as Whisper) during setup or from the phone's device page in **Settings → Devices & services → Kiosk Satellite HomeAssistant Intercom**. A Home Assistant administrator can use the **Speech-to-text entity** dropdown under **Configuration** to choose an `stt.*` entity or select **None**. Changes apply to new transcriptions without reloading the phone or clearing saved recordings. **None** is the English display label for no provider; because this is a configuration entity, only an authenticated administrator can change it, so an automation calling `select.select_option` will be refused.

A selected provider automatically transcribes saved broadcasts in either mode. With **None**, no audio is sent to a provider. When transcription succeeds, the text appears below that recording's **Play** button and is included in the text notification when audible announcements are off. If there is no transcript, the notification names the sending kiosk instead. On upgrade, a provider selected while the old transcription switch was off is cleared; select it again if you want transcription.

A phone that is already in a call or listening to an announcement answers Busy, so the kiosk skips it and keeps talking to everyone else. Do not disturb refuses calls but still accepts a delivered announcement for saved playback (in practice, one started from another phone in this integration; a kiosk sender skips Do-not-disturb peers). The phone tells the kiosk it is done on the audio connection. It does not send the call hang-up that would stop the announcement for the other kiosks.

### Incoming-call notifications

The interface supports English and French and follows the language selected in Home Assistant. Call and announcement notifications use Home Assistant’s system language; unsupported languages fall back to English.

Tap a call or text announcement notification on iPhone or Android to open that phone's intercom dashboard. Incoming-call notifications also offer **Open** and **Decline** actions. The integration asks the Companion app to clear a call notification when it is no longer needed; iOS may only clear it if the Companion app was used recently.

On Android, open the phone's intercom device in **Settings → Devices & services** to set its notification options. **Notification channel** selects an Android Companion app channel; leave it empty for the default. **Notification vibration pattern** accepts comma-separated durations in milliseconds, alternating off and on (for example, `0, 500, 200, 500`). Leave it empty to use the channel's existing setting. **Keep call notification until call ends** makes the Android notification persistent and keeps it visible when tapped. These settings apply to subsequent calls, are independent for each phone, and do not change iOS notification behavior.

Android controls notification sounds in the phone's Companion app notification-channel settings, where you can select a sound for the chosen channel. On Android 8 and later, a channel's initial vibration pattern is retained by Android; change it in the phone's channel settings or choose a new channel if needed. Android 14 and later may allow persistent notifications to be dismissed manually. Delivery and clearing depend on the Companion app and the device. See the [Companion notification documentation](https://companion.home-assistant.io/docs/notifications/notifications-basic/) and [sound settings](https://companion.home-assistant.io/docs/notifications/notification-sounds/).

The intercom is not a background calling service, and notifications may not always arrive. Home Assistant's view visibility hides other users' tabs; it does not prevent someone from opening a view directly. Calls remain limited to the Home Assistant user assigned to that phone.

### Call-state entities for automations

Each phone also exposes read-only entities on its device page, updated as calls happen:

- **Ringing** binary sensor — on while an incoming call rings.
- **In call** binary sensor — on while a call is connected.
- **Call state** sensor — `idle`, `ringing`, `calling`, `connecting`, `in_call`, `listening`, or `ending`, with `kind`, `direction`, `last_outcome`, `last_reason`, and `last_ended_at` attributes.
- **Call event** event entity — fires `ringing`, `answered`, `connected`, `declined`, `missed`, `ended`, `announcement_started`, and `announcement_ended`, with kind/direction attributes. `announcement_started` fires only once a listener actually connects, and `announcement_ended` only if it started.

These describe the phone only. Kiosk state is already available from the kiosk's ESPHome sensors and events, so it is not mirrored here. Caller identity is deliberately not included: unlike the phone's card and notifications, which are restricted to the assigned user, standard entities can be read by any Home Assistant user who can read entities (including the built-in Users and Read only groups) and are retained by Recorder. The entities therefore expose only that a call or announcement is happening, its kind and direction, and how it ended — not who called.

Flash lights when the phone rings:

```yaml
automation:
  - alias: Flash lights on intercom ring
    triggers:
      - trigger: state
        entity_id: binary_sensor.phone_ringing
        to: "on"
    actions:
      - action: light.turn_on
        target:
          entity_id: light.hallway
        data:
          flash: short
```

Pause media during a call, and resume after:

```yaml
automation:
  - alias: Pause media during intercom call
    triggers:
      - trigger: state
        entity_id: binary_sensor.phone_in_call
        to: "on"
    actions:
      - action: media_player.media_pause
        target:
          entity_id: media_player.living_room
  - alias: Resume media after intercom call
    triggers:
      - trigger: state
        entity_id: binary_sensor.phone_in_call
        to: "off"
    actions:
      - action: media_player.media_play
        target:
          entity_id: media_player.living_room
```

Entity IDs depend on the phone's device name; check the phone's device page for yours.

## If something isn't working

- **A kiosk or phone doesn't appear:** Check that the kiosk's discovery and intercom settings are enabled, that it uses the same key, and that it can reach Home Assistant. Allow a little time for devices to appear.
- **A screenless kiosk rings and nobody picks up.** Check **Answer mode** on the kiosk's remote admin **Intercom** tab. In **Ring** mode, press the Action button on a supported Echo Dot running Kiosk Satellite. For unattended pickup, select **Answer automatically**. The kiosk chimes and waits three seconds before connecting. [Kiosk Satellite intercom settings](https://github.com/jxlarrea/kiosk-satellite/blob/main/docs/intercom.md#a-call-coming-in) · [Echo Dot button guide](https://github.com/jxlarrea/kiosk-satellite/blob/main/docs/echo-dot.md#the-buttons)
- **You don't receive a notification:** Make sure you selected the correct phone during setup, and [test its Mobile App notification action](#companion-app-notification-entity-is-missing).
- **You can't be heard:** Allow microphone access, keep the intercom view open, and hold the talk button or switch to hands-free. Check the kiosk's microphone and talk settings too.
- **The dashboard doesn't appear.** Check Home Assistant's notifications for a Phone Intercom setup message. If you manage Lovelace resources in YAML, add `/kiosk_phone_intercom/card.js` to your existing `lovelace.resources` list with `type: module`, reload the resources, then reload the integration. To restore a card on an existing phone view, add a Manual card with `type: custom:kiosk-phone-intercom-card`. If the same user has several phones, set the card's `entry_id` to the value in that phone's management page URL.

### Companion app notification entity is missing

1. On the phone, open the Companion app, confirm it's connected to the same Home Assistant instance, and allow notifications in the phone's system settings.
2. In Home Assistant, go to **Settings → Devices & services** and open **Mobile App**. Open the device for that phone and check that it has an enabled `notify.*` entity (for example, `notify.kitchen_phone`). If the entity is disabled, enable it. If the phone isn't listed, finish setting up the Companion app. If you don't see **Mobile App** at all, check that the [Mobile App integration is enabled](https://www.home-assistant.io/integrations/mobile_app/#configuration).
3. As a Home Assistant administrator, open **Settings → Tools → Actions** (**Developer Tools → Actions** on older versions). Find the phone's `notify.mobile_app_*` action, enter a message, and run it to check that the phone receives it. This is an action, not the entity you select in the intercom form. If the action is missing, relaunch the Companion app and restart Home Assistant, then check again. See [Companion app notification troubleshooting](https://companion.home-assistant.io/docs/troubleshooting/faqs/) if it's still missing or the test message doesn't arrive.
4. If you were blocked during setup, reopen **Add integration** once the phone's notification entity and action are available. Select the phone's entity; other notification integrations and the generic `notify.send_message` action aren't substitutes.

## Development demo

To try a checked-out PR in a temporary Home Assistant instance and record the setup for review, see the [local demo recorder](tools/demo/README.md). No GitHub Actions workflow is required.

## About Kiosk Satellite

[Kiosk Satellite](https://github.com/jxlarrea/kiosk-satellite) is the project that provides the kiosk intercom this integration connects to. This integration is a separate project and is not endorsed by the Kiosk Satellite author.


## License

The original work in this project is available under the [MIT License](LICENSE).
The documentation screenshots include Home Assistant material with separate terms; see [License information](LICENSE-INFO.md) and the
[third-party notices](custom_components/kiosk_phone_intercom/THIRD-PARTY-NOTICES.md).
