-- hydra_lipsync.lua: asks Hydra Sound for the lip-sync delay of what mpv is about to play.
-- Made by Hydra Sound: Calibrate -> Lip Sync (iPhone). Save it in mpv's "scripts" folder
-- (Windows: %APPDATA%\mpv\scripts). It works with Jellyfin MPV Shim too.
--
-- A format that was not measured, or a box that does not answer, means: no delay (0).
-- It never stops or holds up a film.

local utils = require("mp.utils")
local options = require("mp.options")

local opt = {
    url = "http://hydrasound.local:8000",
    timeout = 2,    -- seconds to wait for the box
    osd = true,     -- say on the screen what was set
}
options.read_options(opt, "hydra_lipsync")

local serial = 0      -- a newer question makes older answers worthless
local done_key = nil  -- what the present delay belongs to
local known = {}      -- answers of this session, used at once when the same format comes again
local timer = nil

local function say(text)
    mp.msg.info(text)
    if opt.osd then mp.osd_message(text, 3) end
end

local function set_delay(seconds)
    local now = mp.get_property_number("audio-delay", 0)
    if math.abs(now - seconds) > 0.0005 then
        mp.set_property_number("audio-delay", seconds)
    end
end

-- Text for a web address
local function esc(s)
    return (tostring(s or ""):gsub("[^%w%.%-_]", function(c) return string.format("%%%02X", string.byte(c)) end))
end

local function audio_track()
    for _, t in ipairs(mp.get_property_native("track-list") or {}) do
        if t.type == "audio" and t.selected then return t end
    end
end

-- What is playing, or nil while mpv does not know it yet
local function question()
    local track = audio_track()
    local format = mp.get_property("audio-params/format")
    if not track or not format then return nil end
    local fps = mp.get_property_number("container-fps", 0)
    local title = track.title or ""
    return "fps=" .. string.format("%.3f", fps)
        .. "&codec=" .. esc(track.codec)
        .. "&profile=" .. esc(track["codec-profile"])
        .. "&title=" .. esc(title)
        .. "&bitstream=" .. (format:sub(1, 5) == "spdif" and "yes" or "no")
        .. "&name=" .. esc(utils.join_path("", mp.get_property("filename", "")):sub(1, 120))
        .. "&media=" .. esc(mp.get_property("media-title", ""):sub(1, 120))
end

local function use(answer, key)
    local ms = tonumber(answer.delay_ms) or 0
    set_delay(ms / 1000)
    done_key = key
    if answer.reason == "ok" then
        say(string.format("Lip sync: %+d ms (%s, %s)", ms, answer.sound or "?", answer.rate or "?"))
    elseif answer.reason == "test clip" then
        say("Lip sync: 0 ms (test clip)")
    else
        say(string.format("Lip sync: 0 ms (%s, %s: not measured)", answer.sound or "?", answer.rate or "?"))
    end
end

local function ask()
    timer = nil
    local q = question()
    if not q or q == done_key then return end
    serial = serial + 1
    local mine = serial
    if known[q] then set_delay((tonumber(known[q].delay_ms) or 0) / 1000) end
    mp.command_native_async({
        name = "subprocess", playback_only = false, capture_stdout = true, capture_stderr = true,
        args = {"curl", "-s", "-S", "--max-time", tostring(opt.timeout), opt.url .. "/api/lipsync/mpv?" .. q},
    }, function(ok, result)
        if mine ~= serial then return end
        local answer = ok and result and result.status == 0 and utils.parse_json(result.stdout or "") or nil
        if type(answer) == "table" and answer.ok then
            known[q] = answer
            use(answer, q)
        elseif known[q] then
            use(known[q], q)
        else
            set_delay(0)
            done_key = q
            mp.msg.warn("Hydra Sound did not answer at " .. opt.url .. ": no lip-sync delay. " .. ((result and result.stderr) or ""))
        end
    end)
end

-- Other scripts may choose another sound track just after loading, so wait a moment for things to settle
local function soon()
    if timer then timer:kill() end
    timer = mp.add_timeout(0.3, ask)
end

-- MPV Shim can load a script twice; the second copy has another name and stays quiet
if mp.get_script_name() == "hydra_lipsync" then
    mp.register_event("start-file", function()
        serial = serial + 1
        done_key = nil
    end)
    mp.register_event("file-loaded", soon)
    mp.observe_property("audio-params", "native", function(_, v) if v then soon() end end)
    mp.observe_property("aid", "native", soon)
end
