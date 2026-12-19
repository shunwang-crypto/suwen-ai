/** Display only: retain stored options and the letter submitted for grading. */
export function optionLetter(index: number): string {
  return String.fromCharCode(65 + index);
}

export function optionDisplayText(text: string, index: number): string {
  const letter = optionLetter(index);
  // A.x is a possible expression; a plain dot requires a separator.
  const prefix = new RegExp(`^\\s*(?:${letter}[.．:：]\\s+|${letter}[、)）]\\s*|[（(]${letter}[）)]\\s*)`);
  return text.replace(prefix, "");
}
