import { fetchChannels, logoImage } from "./channels.js";

function tile(channel) {
  const link = document.createElement("a");
  link.className = "logo";
  link.href = `/watch/${channel.slug}`;
  link.title = channel.name;
  link.append(
    logoImage(channel, channel.name, () => link.replaceChildren(channel.name)),
  );
  const item = document.createElement("li");
  item.append(link);
  return item;
}

try {
  const channels = await fetchChannels();
  document.getElementById("grid").replaceChildren(...channels.map(tile));
} catch {
  document.getElementById("status").textContent = "Could not load channels.";
}
