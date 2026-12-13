local DocumentRegistry = require("document/documentregistry")
local InputContainer = require("ui/widget/container/inputcontainer")
local Dispatcher = require("dispatcher")
local logger = require("logger")
local _ = require("gettext+")
local OfflineAlertDialog = require("OfflineAlertDialog")

local Backend = require("Backend")
local CbzDocument = require("extensions/CbzDocument")
local ConfirmBox = require("ui/widget/confirmbox")
local TextViewer = require("ui/widget/textviewer")
local UIManager = require("ui/uimanager")
local LibraryView = require("LibraryView")
local StartupErrors = require("StartupErrors")
local MangaReader = require("MangaReader")
local Testing = require("testing")

require("RakuyomiShared")

local disable_logging = G_reader_settings:isTrue("rakuyomi_disable_logging")
if disable_logging then logger:setLevel(logger.levels.err) end

local Rakuyomi = InputContainer:extend({
  name = "rakuyomi"
})

-- We can get initialized from two contexts:
-- - when the `FileManager` is initialized, we're called
-- - when the `ReaderUI` is initialized, we're also called
-- so we should register to the menu accordingly
function Rakuyomi:init()
  if self.ui.name == "ReaderUI" then
    MangaReader:initializeFromReaderUI(self.ui)
  else
    self.ui.menu:registerToMainMenu(self)
  end

  CbzDocument:register(DocumentRegistry)
  Dispatcher:registerAction("start_library_view", {
    category = "none",
    event = "StartLibraryView",
    title = _("Rakuyomi"),
    general = true
  })

  Testing:init()
  Testing:emitEvent('initialized')
end

function Rakuyomi:onStartLibraryView()
  if self.ui.name == "ReaderUI" then
    MangaReader:initializeFromReaderUI(self.ui)
  else
    self:openLibraryView()
  end
end

function Rakuyomi:addToMainMenu(menu_items)
  menu_items.rakuyomi = {
    text = _("Rakuyomi"),
    sorting_hint = "search",
    callback = function()
      self:openLibraryView()
    end
  }
end

function Rakuyomi:showErrorDialog()
  local logs = Backend.getLogs()
  local message, can_retry = StartupErrors.explain(logs)

  local dialog
  local show_details = {
    text = _("Show details"),
    callback = function()
      UIManager:show(TextViewer:new {
        title = _("Startup log"),
        text = logs ~= "" and logs or _("No log messages were recorded."),
      })
    end,
  }

  if can_retry then
    dialog = ConfirmBox:new {
      text = message,
      icon = "notice-warning",
      ok_text = _("Retry"),
      ok_callback = function()
        Backend.cleanup()
        Backend.getBackend()
      end,
      cancel_text = _("Close"),
      other_buttons = { { show_details } },
    }
  else
    -- retrying cannot fix these, so only offer the details
    dialog = ConfirmBox:new {
      text = message,
      icon = "notice-warning",
      ok_text = show_details.text,
      ok_callback = show_details.callback,
      cancel_text = _("Close"),
    }
  end

  UIManager:show(dialog)
end

---@class OpenOptions
---@field hideTopClose? boolean - Whether to hide the top close button
---@field focus_manga_id? string
---@field focus_manga_source_id? string
---@param options OpenOptions?
function Rakuyomi:openLibraryView(options)
  Backend.getBackend()
  if not Backend.getInitialized() then
    self:showErrorDialog()

    return
  end

  LibraryView:fetchAndShow(nil, nil, options)
  OfflineAlertDialog:showIfOffline()
end

function Rakuyomi:openFromToolbar()
  self:openLibraryView()
end

return Rakuyomi
