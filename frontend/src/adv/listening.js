// @ts-check
// The character takes in what the player said at once, instead of standing still until the reply comes.

const ASKS = /[?？]|吗[。！!~～…]*$|呢[。！!~～…]*$|什么|怎么|为什么|哪|谁|几点|多少/;
const TROUBLED = /累|难过|伤心|难受|不舒服|生病|失眠|害怕|孤独|寂寞|压力|哭|烦|糟|没考好|失败|对不起|抱歉/;

/** Picks how to listen: leaning in to a question or a worry, a nod to the rest, never the same twice in a row. */
export function createListener() {
  /** @type {string | null} */
  let last = null;
  /**
   * @param {unknown} text what the player said
   * @returns {'nod' | 'lean-in' | null}
   */
  return (text) => {
    if (typeof text !== 'string' || !text.trim()) return null;
    const motion = ASKS.test(text) || TROUBLED.test(text) ? 'lean-in' : 'nod';
    last = motion === last ? null : motion;
    return /** @type {'nod' | 'lean-in' | null} */ (last);
  };
}
