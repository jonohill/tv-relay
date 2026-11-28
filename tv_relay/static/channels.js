export async function fetchChannels() {
  const response = await fetch("/channels");
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

/** Create a logo image that calls onMissing if it cannot load. */
export function logoImage(channel, alt, onMissing) {
  const img = document.createElement("img");
  img.alt = alt;
  img.addEventListener("error", onMissing);
  img.src = channel.logo;
  return img;
}
