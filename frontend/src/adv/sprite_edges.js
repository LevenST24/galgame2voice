// @ts-check
/**
 * sprite_edges.js - a portrait that brings its own background (card art, a photo) would stand on
 * the stage as a hard-edged rectangle. Its edges fade into the place instead.
 */
const SAMPLE = 16;
const SOFT = Object.freeze({
  maskImage: 'linear-gradient(to right, transparent, #000 20%, #000 80%, transparent), linear-gradient(to bottom, transparent, #000 12%)',
  maskComposite: 'intersect',
});
const PLAIN = Object.freeze({ maskImage: '', maskComposite: '' });
/** @type {Map<string, boolean>} */
const known = new Map();

/**
 * Whether the picture is solid all the way round. A cut-out has clear pixels along its border.
 * @param {any} image
 * @param {Document | any} doc
 */
export function hasSolidBorder(image, doc) {
  const canvas = doc.createElement('canvas');
  const context = canvas.getContext?.('2d');
  if (!context) return false;
  canvas.width = canvas.height = SAMPLE;
  context.drawImage(image, 0, 0, SAMPLE, SAMPLE);
  const { data } = context.getImageData(0, 0, SAMPLE, SAMPLE);
  for (let y = 0; y < SAMPLE; y += 1) {
    for (let x = 0; x < SAMPLE; x += 1) {
      const border = x === 0 || y === 0 || x === SAMPLE - 1 || y === SAMPLE - 1;
      if (border && data[(y * SAMPLE + x) * 4 + 3] < 250) return false;
    }
  }
  return true;
}

/**
 * The style that suits a decoded portrait; always sets both properties, since buffers are reused.
 * @param {any} image
 * @param {string} url
 * @param {Document | any} doc
 */
export function edgeStyle(image, url, doc) {
  let solid = known.get(url);
  if (solid === undefined) {
    // A picture that can't be read back (another origin) stays as it is.
    try { solid = hasSolidBorder(image, doc); } catch { solid = false; }
    known.set(url, solid);
  }
  return solid ? SOFT : PLAIN;
}
