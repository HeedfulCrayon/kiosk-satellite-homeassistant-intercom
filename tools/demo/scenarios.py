"""UI flows that run after generic install, registration, and setup."""
import asyncio
import json
import re
import subprocess
import time

from playwright.async_api import expect

from harness import caption, HA, COMPONENT, KIOSK_NAME


async def setup_only(page, instance, entry, dash, card, mark_audio):
    await caption(page, 'Setup verified · the phone dashboard can see the simulated kiosk', 2.3)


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


SCENARIOS = {
    'setup': setup_only,
    'announcements': announcements,
    'announcement-controls': announcement_controls,
    'announcement-deletion': announcement_deletion,
}
