"""UI flows that run after generic install, registration, and setup."""
import asyncio
from contextlib import AsyncExitStack
import json
import re
import subprocess
import time

from playwright.async_api import expect

from harness import caption, HA, COMPONENT, KIOSK_IP, KIOSK_NAME


async def setup_only(page, instance, entry, dash, card, mark_audio):
    await caption(page, 'Setup verified · the phone dashboard can see the simulated kiosk', 2.3)


async def go2rtc_doorbell(page, instance, entry, dash, card, mark_audio):
    hass = instance.hass
    bell, contact = 'binary_sensor.demo_bell', 'binary_sensor.demo_contact'
    hass.states.async_set(bell, 'off', {'friendly_name': 'Demo call button'})
    hass.states.async_set(contact, 'off', {'friendly_name': 'Demo gate contact', 'device_class': 'opening'})
    phone = hass.data[COMPONENT]['entries'][entry.entry_id]['bridge']
    await page.goto(HA + '/config/integrations', wait_until='domcontentloaded')
    await page.get_by_role('button', name='Add integration', exact=False).first.click()
    await page.get_by_placeholder('Search for a brand name').fill('Kiosk Satellite')
    await page.get_by_role('button', name='Kiosk Satellite HomeAssistant Intercom', exact=False).click()
    flow = page.locator('dialog-data-entry-flow')
    await flow.get_by_text('Go2rtc intercom (doorbell or gate)', exact=True).click()
    stream = flow.get_by_role('textbox', name='Local go2rtc RTSP URL', exact=False)
    await expect(stream).to_be_visible()
    await caption(page, 'Go2rtc device setup · call button, gate contact, and recipients', 1.4, side=True)
    await flow.get_by_role('textbox', name='Name shown to recipients', exact=False).fill('Demo Gate')
    await stream.fill(f'rtsp://{KIOSK_IP}:8554/gate')
    await flow.locator('input[type=password]').fill(instance.intercom_key)
    for i, name in enumerate(('Demo call button', 'Demo gate contact')):
        await flow.locator('ha-selector-entity ha-picker-field button').nth(i).click()
        await flow.locator('ha-list-item-option').filter(has_text=name).click()
    chip = flow.get_by_role('button', name=f'Remove Demo Phone ({phone.virtual_id})', exact=True)
    if not await chip.is_visible():
        await flow.get_by_role('toolbar', name='Devices to ring').get_by_role('button', name='Add', exact=True).click()
        await flow.get_by_text(f'Demo Phone ({phone.virtual_id})', exact=True).click()
    await expect(chip).to_be_visible()
    await caption(page, 'Open the gate to end the call; the sensor never unlocks it', 1.6, side=True)
    await flow.locator('ha-button').filter(has_text='Submit').click()
    finish = flow.get_by_role('button', name='Skip and finish', exact=True)
    await expect(finish).to_be_visible(timeout=12000)
    await finish.click()

    door_entry = next(e for e in hass.config_entries.async_entries(COMPONENT) if e.data.get('kind') == 'go2rtc')
    assert door_entry.state.value == 'loaded' and door_entry.data['ring_targets'] == [phone.virtual_id]
    door = hass.data[COMPONENT]['go2rtc_entries'][door_entry.entry_id]['bridge']
    async with asyncio.timeout(8):
        while phone.virtual_id not in door.discovery.peers:
            await asyncio.sleep(.1)
    await page.goto(dash, wait_until='domcontentloaded')
    await expect(card.get_by_role('button', name='Call', exact=True)).to_be_enabled()
    hass.states.async_set(bell, 'on')
    answer = card.get_by_role('button', name='Answer', exact=True)
    await expect(answer).to_be_visible()
    assert door.call.state == 'calling' and door.call.media_task is None
    await caption(page, 'Simulated button press → the selected phone rings', 2.3)
    hass.states.async_set(contact, 'on')
    await expect(answer).to_be_hidden()
    assert door.call is None and phone.call is None and door.last_reason == 'Door opened'
    await caption(page, 'Simulated gate opened → the ring stops, no speaker session opened', 2.5)
    print('Go2rtc doorbell UI verified: setup, target selection, ring, and contact cancellation', flush=True)


def speech(text):
    wav = subprocess.run(['espeak-ng', '-v', 'en-us', '-s', '155', '--stdout', text],
                         stdout=subprocess.PIPE, check=True).stdout
    return subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-i', 'pipe:0',
                           '-ac', '1', '-ar', '16000', '-f', 's16le', 'pipe:1'],
                          input=wav, stdout=subprocess.PIPE, check=True).stdout


async def announcements(page, instance, entry, dash, card, mark_audio, *, verify_controls=False, verify_deletion=False):
    from homeassistant.helpers import entity_registry as er

    live_pcm, saved_pcm = await asyncio.gather(
        asyncio.to_thread(speech, 'Dinner is ready. Please meet in the kitchen in five minutes.'),
        asyncio.to_thread(speech, 'Reminder: the front door is locked. The spare keys are on the counter.'),
    )
    print('Announcement: live', flush=True)
    live_start = time.monotonic()
    live = asyncio.create_task(instance.broadcast(live_pcm))
    await expect(card.get_by_text('You can hear the kiosk. Your microphone stays off.')).to_be_visible()
    await expect(card.get_by_role('button', name='Reply', exact=True)).to_be_enabled()
    await caption(page, 'Live announcement · audio from the kiosk, microphone off', .15)
    await live
    mark_audio('live', live_start)
    await asyncio.sleep(1.0)

    dismiss = asyncio.create_task(instance.broadcast(dismiss=True))
    await expect(card.get_by_role('button', name='Dismiss', exact=True)).to_be_enabled()
    await caption(page, 'Dismiss leaves the announcement only on this phone', 1.6)
    await card.get_by_role('button', name='Dismiss', exact=True).click()
    await dismiss
    await expect(card.get_by_role('button', name='Call', exact=True)).to_be_enabled()
    await asyncio.sleep(.65)

    reg = er.async_get(instance.hass)
    switch_id = reg.async_get_entity_id('switch', COMPONENT, entry.entry_id + '_play_announcements_live')
    assert switch_id, "This revision does not have the announcement playback setting"
    switch = reg.async_get(switch_id)
    assert switch is not None and switch.device_id and instance.hass.states.get(switch_id).state == 'on'
    await page.goto(HA + '/config/devices/device/' + switch.device_id, wait_until='domcontentloaded')
    # Older revisions used a different label for this same switch.
    control = page.get_by_role('switch', name=re.compile(r'^Toggle Demo Phone (Audible announcements|Play announcements live)$'))
    await expect(control).to_be_visible()
    await caption(page, '3. On the phone’s device page, turn off live announcement audio', 2.0)
    box = await control.bounding_box()
    assert box
    await page.mouse.click(box['x'] + box['width']/2, box['y'] + box['height']/2)
    for _ in range(40):
        if instance.hass.states.get(switch_id).state == 'off':
            break
        await asyncio.sleep(.1)
    assert instance.hass.states.get(switch_id).state == 'off'
    await asyncio.sleep(.85)

    await page.goto(dash, wait_until='domcontentloaded')
    await expect(card.get_by_role('button', name='Call', exact=True)).to_be_enabled()
    print('Announcement: saved', flush=True)
    saved = asyncio.create_task(instance.broadcast(saved_pcm, check_saved=True))
    await expect(card.get_by_text('Live playback is off.', exact=False)).to_be_visible()
    await caption(page, 'This announcement is being saved, not played live', .2)
    await saved
    await expect(card.get_by_role('heading', name='Saved announcements')).to_be_visible()
    await caption(page, '4. Under Saved announcements, press Play to listen', 1.65)
    print('Announcement: replay', flush=True)
    play = card.get_by_role('button', name='Play', exact=True)
    if verify_controls:
        await expect(play).to_have_count(2)
        await expect(play.last.locator('ha-icon[icon="mdi:play"]')).to_be_visible()
        await expect(card.locator('.error')).to_be_empty()
        await caption(page, 'The saved recording appears without an end message', 1.8)
    replay_start = time.monotonic()
    await play.last.click()
    if verify_controls:
        stop = card.get_by_role('button', name='Stop', exact=True)
        await expect(stop.locator('ha-icon[icon="mdi:stop"]')).to_be_visible()
        await expect(play).to_be_enabled()
        await caption(page, 'Only the playing row shows the Stop square', 1.8)
        await stop.click()
        await expect(play).to_have_count(2)
        await expect(play.last.locator('ha-icon[icon="mdi:play"]')).to_be_visible()
        await caption(page, 'Stopped · the row shows the Play triangle again', 1.5)
        print('Verified Play and Stop icons on the selected row', flush=True)
    else:
        await caption(page, 'Replaying the saved audio from Kitchen Kiosk', 5.3)
    mark_audio('replay', replay_start)
    status = (await card.locator('.error').inner_text()).strip()
    assert status == '' or (not verify_controls and status == 'Announcement ended'), status
    assert any('announcement' in json.dumps(push).lower() for push in instance.push)
    if verify_deletion:
        await delete_saved_announcement(page, instance, entry, card, live_pcm)
    await caption(page, 'Done · Phone and kiosk are simulated; transcription was not enabled', 2.65)
    print('Verified announcements walkthrough: live UI, dismiss, saved PCM, replay UI and mock push', flush=True)


async def announcement_controls(page, instance, entry, dash, card, mark_audio):
    await announcements(page, instance, entry, dash, card, mark_audio, verify_controls=True)


async def delete_saved_announcement(page, instance, entry, card, retained_pcm):
    bridge = instance.hass.data[COMPONENT]['entries'][entry.entry_id]['bridge']
    retained, removed = bridge.snapshot()['announcements']
    play = card.get_by_role('button', name='Play', exact=True)
    delete = card.get_by_role('button', name='Delete', exact=True)
    confirm = card.get_by_role('button', name='Delete permanently', exact=True)
    await expect(delete).to_have_count(2)
    await expect(delete.last.locator('ha-icon[icon="mdi:delete"]')).to_be_visible()
    delete_color = await delete.last.evaluate('(button) => getComputedStyle(button).backgroundColor')
    await caption(page, '5. Each saved announcement has a red Delete button with a trash icon', 2)
    await delete.last.click()
    await expect(confirm).to_be_visible()
    await expect(confirm).to_have_css('background-color', delete_color)
    await caption(page, 'Cancel keeps the recording', 1.4)
    await card.get_by_role('button', name='Cancel', exact=True).click()
    await expect(delete).to_have_count(2)
    assert bridge.snapshot()['announcements'] == [retained, removed]
    await delete.last.click()
    await caption(page, 'Confirm to remove only the selected recording', 1.4)
    await confirm.click()
    await expect(play).to_have_count(1)
    assert bridge.snapshot()['announcements'] == [retained]
    assert bridge.announcement_pcm(removed['id']) is None
    assert bridge.announcement_pcm(retained['id']) == retained_pcm
    await caption(page, 'One recording removed; the other is still available', 2)
    await page.reload(wait_until='domcontentloaded')
    await expect(play).to_have_count(1)
    await caption(page, 'Reloaded dashboard · the deleted recording stays gone', 2)
    print('Verified cancellation, per-recording deletion, retained audio and dashboard reload', flush=True)


async def announcement_deletion(page, instance, entry, dash, card, mark_audio):
    await announcements(page, instance, entry, dash, card, mark_audio, verify_deletion=True)


async def phone_announcement(page, instance, entry, dash, card, mark_audio):
    from custom_components.kiosk_phone_intercom.bridge import Bridge
    from custom_components.kiosk_phone_intercom.mdns import Announcer, announcement

    async def no_push(_call):
        pass  # These receivers model kiosks, not Companion notification targets.

    await instance.announcer.stop()
    instance.announcer = None
    async with AsyncExitStack() as cleanup:
        receivers = []
        for name in ('Office Kiosk', 'Hallway Kiosk'):
            kiosk_id = 'demo-' + name.lower().split()[0]
            receiver = Bridge(instance.intercom_key, KIOSK_IP, 0, kiosk_id, name, lambda *_: None, no_push)
            await receiver.start()
            cleanup.push_async_callback(receiver.stop)
            packet = (kiosk_id, name, KIOSK_IP, receiver.port)
            announcer = Announcer(KIOSK_IP, announcement(*packet), announcement(*packet, 0))
            await announcer.start()
            cleanup.push_async_callback(announcer.stop)
            receivers.append(receiver)
            kiosk = card.locator('.kiosk').filter(has_text=name)
            await expect(kiosk.get_by_role('button', name='Call')).to_be_enabled()
        button = card.get_by_role('button', name='Announce to all')
        await expect(button).to_be_enabled()
        # Observe the real Chromium capture lifecycle without replacing its stream.
        await page.evaluate('''() => {
          const media = navigator.mediaDevices;
          const acquire = media.getUserMedia.bind(media);
          const tracks = [];
          let requests = 0;
          media.getUserMedia = async constraints => {
            requests++;
            const stream = await acquire(constraints);
            tracks.push(...stream.getAudioTracks());
            return stream;
          };
          window.demoMicrophone = () => ({requests, live: tracks.filter(t => t.readyState === 'live').length});
        }''')
        await caption(page, 'Real Home Assistant card · simulated kiosks and microphone', 2)
        await button.click()
        talk = card.get_by_role('button', name='Hold to talk, release to mute')
        await expect(talk).to_be_visible()
        # PTT is ready as soon as one peer connects; a second can join later.
        async with asyncio.timeout(5):
            while not all(peer.call and peer.call.socket for peer in receivers):
                await asyncio.sleep(.05)
        assert all(not peer.call.recorded for peer in receivers)
        assert await page.evaluate('demoMicrophone()') == {'requests': 0, 'live': 0}
        await caption(page, 'Both kiosks connected · microphone is off until you hold', 1.8)
        await talk.hover()

        async def wait_for_audio():
            while not all(peer.call and any(peer.call.recorded) for peer in receivers):
                await asyncio.sleep(.05)

        await page.mouse.down()
        try:
            await expect(talk).to_have_text('Announcing… release to mute')
            await asyncio.wait_for(wait_for_audio(), 5)
            assert await page.evaluate('demoMicrophone()') == {'requests': 1, 'live': 1}
            await caption(page, 'Both simulated kiosks received live microphone audio', 1.5)
        finally:
            await page.mouse.up()
        await expect(talk).to_have_text('Hold to talk')
        assert await page.evaluate('demoMicrophone()') == {'requests': 1, 'live': 0}
        # Let in-flight frames drain and measure a full quiet interval on both sockets.
        await asyncio.sleep(.25)
        received = [len(peer.call.recorded) for peer in receivers]
        await caption(page, 'Release to mute · tap End announcement when finished', 1.4)
        assert [len(peer.call.recorded) for peer in receivers] == received
        await card.get_by_role('button', name='End announcement').click()
        await expect(button).to_be_enabled()
        async with asyncio.timeout(4):
            while any(peer.call is not None for peer in receivers):
                await asyncio.sleep(.05)
        assert all(peer.saved_announcements and any(peer.saved_announcements[-1].pcm) for peer in receivers)
        await caption(page, 'Announcement ended on both kiosks · back to the dashboard', 2.5)
        print('Verified phone announcement: muted at start, live microphone PCM on both receivers, both sessions ended', flush=True)


async def video_calls(page, instance, entry, dash, card, mark_audio):
    peer = instance.video_peer
    bridge = instance.hass.data['kiosk_phone_intercom']['entries'][entry.entry_id]['bridge']
    await page.evaluate('''() => {
      const media = navigator.mediaDevices;
      const acquire = media.getUserMedia.bind(media);
      const tracks = [];
      let requests = 0;
      media.getUserMedia = async constraints => {
        if (constraints.video) requests++;
        const stream = await acquire(constraints);
        tracks.push(...stream.getVideoTracks());
        return stream;
      };
      window.demoCamera = () => ({requests, live: tracks.filter(t => t.readyState === 'live').length});
    }''')
    voice_call = card.get_by_role('button', name='Call', exact=True)
    video_call = card.get_by_role('button', name='Video call', exact=True)
    remote = card.locator('canvas.intercom-remote')
    self_view = card.locator('video.intercom-self')
    binary = {'received': 0, 'sent': 0}

    def watch(socket):
        if not socket.url.endswith('/api/kiosk_phone_intercom/video'):
            return

        def count(direction):
            def frame(data):
                if isinstance(data, bytes):
                    binary[direction] += 1
            return frame

        socket.on('framereceived', count('received'))
        socket.on('framesent', count('sent'))

    page.on('websocket', watch)
    for button, label, icon in ((voice_call, 'Call', 'mdi:phone'), (video_call, 'Video call', 'mdi:video')):
        await expect(button).to_be_enabled()
        await expect(button).to_have_text('')
        await expect(button).to_have_attribute('title', label)
        await expect(button.locator(f'ha-icon[icon="{icon}"] svg')).to_be_visible()
        bounds = await button.bounding_box()
        assert bounds and bounds['width'] >= 44 and bounds['height'] >= 44
    await caption(page, 'Handset for voice · camera for video · simulated kiosk', 2.5)
    async with peer.ring_phone(bridge) as client:
        await expect(card.locator('.call-label')).to_have_text('Incoming video call')
        await expect(remote).to_be_hidden()
        assert await page.evaluate('demoCamera()') == {'requests': 0, 'live': 0}
        await caption(page, 'Incoming video call · no picture or phone camera before Answer', 1.7)
        await card.get_by_role('button', name='Answer', exact=True).click()
        async with peer.connect_incoming_audio(client):
            await expect(remote).to_be_visible(timeout=10000)
            assert await remote.evaluate('''canvas => {
              const {data} = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height);
              return canvas.width === 480 && new Set(data).size > 32;
            }''')
            assert await page.evaluate('demoCamera()') == {'requests': 0, 'live': 0}
            assert binary['received'] > 0 and binary['sent'] == 0
            await expect(card.get_by_role('button', name='Hold to talk', exact=False)).to_be_visible()
            await caption(page, 'Kiosk picture received · phone camera is still off', 2.2)
            await card.get_by_role('button', name='Hang up', exact=True).click()
            await asyncio.wait_for(peer.hung_up.wait(), 5)
    await expect(video_call).to_be_enabled()
    await caption(page, 'Start a video call from the phone', 1.5)
    await video_call.click()
    await asyncio.wait_for(peer.video_open.wait(), 8)
    await expect(self_view).to_be_hidden()
    assert not peer.frames and await page.evaluate('demoCamera()') == {'requests': 0, 'live': 0}
    await caption(page, 'The phone camera stays off until the kiosk answers', 1.5)
    await peer.answer_outgoing()
    async with peer.outgoing_camera():
        await expect(self_view).to_be_visible(timeout=10000)
        await expect(remote).to_be_visible(timeout=10000)
        await peer.verify_phone_frame()
        assert await page.evaluate('demoCamera()') == {'requests': 1, 'live': 1}
        assert binary['sent'] > 0
        await caption(page, 'Two-way video · simulated kiosk decoded the phone picture', 2.1)
        talk = card.get_by_role('button', name='Hold to talk', exact=False)
        await expect(talk).to_be_visible()
        await card.get_by_role('button', name='Turn camera off', exact=True).click()
        await expect(self_view).to_be_hidden()
        await expect(remote).to_be_visible()
        assert await page.evaluate('demoCamera()') == {'requests': 1, 'live': 0}
        async with asyncio.timeout(4):
            while peer.camera:
                await asyncio.sleep(.05)
        await expect(card.locator('.status')).to_have_text('Call connected.')
        await talk.hover()
        await page.mouse.down()
        try:
            await asyncio.wait_for(peer.voice_pcm.wait(), 6)
            await caption(page, 'Phone camera off · kiosk still sends video and receives voice', 1.8)
        finally:
            await page.mouse.up()
    await card.get_by_role('button', name='Hang up', exact=True).click()
    await asyncio.wait_for(peer.hung_up.wait(), 5)
    await expect(video_call).to_be_enabled()
    await caption(page, 'Call ended · back to the Phone Intercom dashboard', 1.6)
    print('Verified incoming decoded kiosk picture, outgoing decoded phone picture and camera cleanup in Chromium', flush=True)


SCENARIOS = {
    'go2rtc-doorbell': go2rtc_doorbell,
    'setup': setup_only,
    'announcements': announcements,
    'announcement-controls': announcement_controls,
    'announcement-deletion': announcement_deletion,
    'phone-announcement': phone_announcement,
    'video-calls': video_calls,
}
