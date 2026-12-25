// The box `refresh.py` shows when a dashboard rebuild ends.
//
//   osascript -l JavaScript result_box.js '{"title":..,"text":..,"buttons":[..],"ok":true}'
//
// Prints the name of the button that was pressed. It stays until one is: there is no
// timer. An NSAlert rather than AppleScript's `display dialog`, which allows only
// three buttons and so had no room for Close.
//
// A second argument is a PNG path: the box is drawn there and never shown, so a change
// to it can be looked at without a window opening on anyone's screen.
ObjC.import("Cocoa");

const TEXT_WIDTH = 460;

function run(argv) {
  const spec = JSON.parse(argv[0]);
  const app = $.NSApplication.sharedApplication;
  app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);

  const alert = $.NSAlert.alloc.init;
  alert.messageText = $(spec.title);
  alert.icon = $.NSImage.imageNamed($(spec.ok ? "NSFolder" : "NSCaution"));

  const body = $.NSTextField.wrappingLabelWithString($(spec.text));
  body.font = $.NSFont.systemFontOfSize(12);
  body.preferredMaxLayoutWidth = TEXT_WIDTH;
  const fit = body.sizeThatFits($.NSMakeSize(TEXT_WIDTH, 10000));
  body.frame = $.NSMakeRect(0, 0, TEXT_WIDTH, fit.height);
  alert.accessoryView = body;

  spec.buttons.forEach((name) => {
    const button = alert.addButtonWithTitle($(name));
    if (name === "Close") button.keyEquivalent = $("\u001b");
  });

  if (argv.length > 1) {
    alert.layout;
    const view = alert.window.contentView;
    view.wantsLayer = true;
    view.layer.backgroundColor = $.NSColor.windowBackgroundColor.CGColor;
    const image = view.bitmapImageRepForCachingDisplayInRect(view.bounds);
    view.cacheDisplayInRectToBitmapImageRep(view.bounds, image);
    const png = image.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $());
    return png.writeToFileAtomically($(argv[1]), true) ? "drawn" : "not drawn";
  }

  const pressed = Number(alert.runModal) - 1000; // NSAlertFirstButtonReturn
  return spec.buttons[pressed] || "";
}
