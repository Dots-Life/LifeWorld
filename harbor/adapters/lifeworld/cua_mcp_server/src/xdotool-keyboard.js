const KEY_MAP = {
  cmd: "Super_L",
  enter: "Return",
  esc: "Escape",
  backspace: "BackSpace",
  page_up: "Prior",
  page_down: "Next",
  caps_lock: "Caps_Lock",
  print_screen: "Print",
  up: "Up",
  down: "Down",
  left: "Left",
  right: "Right",
  home: "Home",
  end: "End",
  insert: "Insert",
  delete: "Delete",
  tab: "Tab",
  space: "space",
};

function xdotoolKey(key) {
  const lower = key.toLowerCase();
  if (/^f([1-9]|1[0-2])$/.test(lower)) {
    return lower.toUpperCase();
  }
  return KEY_MAP[lower] || lower;
}

export class XdotoolKeyboard {
  constructor(client) {
    this.client = client;
  }

  async press(keys) {
    await this.client.sendCommand("press_keys", { keys: keys.map(xdotoolKey) });
  }

  async keyDown(keys) {
    await this.client.sendCommand("key_down", { keys: keys.map(xdotoolKey) });
  }

  async keyUp(keys) {
    await this.client.sendCommand("key_up", { keys: keys.map(xdotoolKey) });
  }

  async type(text) {
    // Date/numeric controls need actual key events. Unicode prose and long
    // text use the ordinary X11 clipboard: remapping a keycode per Unicode
    // character races the application and can silently drop CJK characters.
    if (/[^\x20-\x7e]/u.test(text) || Array.from(text).length > 256) {
      await this.client.sendCommand("paste_text", { text });
      return;
    }
    await this.client.sendCommand("type_text", { text });
  }
}
