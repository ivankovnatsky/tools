browser.commands.onCommand.addListener(async (command) => {
  let num = parseInt(command.substr(9, 10)) - 1;
  let tabs = await browser.tabs.query({currentWindow: true});
  if (num >= tabs.length) {
    return;
  }
  browser.tabs.update(tabs[num].id, {active: true});
});
