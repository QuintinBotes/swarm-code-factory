/**
 * Finds text a person reads that is written into the code instead of the catalogue.
 * Only the tests use it. It reads the syntax tree, so it knows a label from a class name.
 */

import ts from "typescript";

/** JSX attributes and object properties whose string is shown or read aloud. */
const TEXT_NAMES =
  /^(aria-(label|description|roledescription|valuetext)|title|placeholder|alt|label|description|hint|heading|headline|subtitle|caption|message|tooltip|tagline|blurb|detail|summary|body|verb|noun|what|empty|help|copy|cta|lead|text|note|reason|\w+(Label|Title|Text|Hint|Message|Description|Copy))$/;

/** Names, which are the same in every language. */
const NAMES = new Set([
  "Swarm Code Factory",
  "SCF",
  "GitHub",
  "GitLab",
  "Slack",
  "Jira",
  "Linear",
  "Asana",
  "ClickUp",
  "Trello",
  "Anthropic",
  "K",
]);

/** Elements that show code or keys, not language. */
const CODE_TAGS = new Set(["code", "kbd", "pre", "style", "script", "samp"]);

/** Text for a machine: colour classes, and the words that a spec's grammar is made of. */
const FOR_MACHINES = /(^|\s)(bg|text|border)-[a-z]|^(Given|When|Then) \{\}$/;

const hasWord = (text: string) =>
  /\p{L}/u.test(text) && !NAMES.has(text.trim()) && !FOR_MACHINES.test(text);

/** Whether a string reads as a label, a phrase or a sentence, wherever it stands. */
const isProse = (text: string) => hasWord(text) && /^["“(]?[A-Z]['’]?[a-z]*(\W|$)|^'\w+' [a-z]|^— [a-z]/.test(text) && /[a-z]{2}/.test(text);

/** Whether a string is several plain lower-case words, such as `just now`, and not classes. */
const isPhrase = (text: string) =>
  /^[a-z'’,]+( [a-z'’,]+)+$/.test(text) &&
  !/^openid|\b(flex|grid|block|inline|relative|absolute|border|truncate|capitalize|uppercase|underline|hidden|button)\b/.test(text);

/** Whether a template has a word or a unit of its own, such as `{}m ago`. */
const hasUnit = (text: string) =>
  !/[-=/]\w|\w\(|\\/.test(text) &&
  text.split(/\s+/).some((word) => /^['"“(,:·]*(\{\})?[a-z]+['"”),.:]*$/.test(word));

function calledName(node: ts.CallExpression | ts.NewExpression): string {
  return node.expression.getText();
}

/** Whether `node` is inside something that is never shown as language. */
function isCode(node: ts.Node): boolean {
  for (let at: ts.Node = node; at.parent; at = at.parent) {
    const parent = at.parent;
    if (ts.isJsxElement(parent) && at !== parent.openingElement) {
      if (CODE_TAGS.has(parent.openingElement.tagName.getText())) return true;
    } else if (ts.isJsxAttribute(parent)) {
      const name = parent.name.getText();
      // A component's `value` is often a figure with its unit; an input's is not text.
      const component = /^[A-Z]/.test(parent.parent.parent.tagName.getText());
      if (name === "value" && component) return false;
      if (/^(className|style|rel|key|aria-keyshortcuts|id|href|data-|htmlFor|type|value|d)/.test(name))
        return !TEXT_NAMES.test(name);
    } else if (ts.isCallExpression(parent) || ts.isNewExpression(parent)) {
      // `t` and `rich` read the catalogue; an `Error` is for the developer.
      if (/^(t|rich|cn|cva|console\.\w+|Error|RegExp|\w+Error)$/.test(calledName(parent))) {
        return parent.arguments?.[0] === at || !/^(t|rich)$/.test(calledName(parent));
      }
    } else if (
      ts.isTypeNode(parent) ||
      ts.isImportDeclaration(parent) ||
      ts.isExportDeclaration(parent) ||
      (ts.isExpressionStatement(parent) && ts.isStringLiteral(at)) || // "use client"
      (ts.isCaseClause(parent) && parent.expression === at) ||
      (ts.isBinaryExpression(parent) &&
        /\.(displayName|name|Authorization)$/.test(parent.left.getText()) &&
        parent.operatorToken.getText() === "=") ||
      (ts.isElementAccessExpression(parent) && parent.argumentExpression === at) ||
      (ts.isPropertyAssignment(parent) &&
        (parent.name === at || parent.name.getText() === "key")) ||
      (ts.isBinaryExpression(parent) &&
        /^(={2,3}|!={1,2}|in)$/.test(parent.operatorToken.getText()))
    ) {
      return true;
    } else if (ts.isFunctionLike(parent) && ts.isBlock(at)) {
      return false;
    }
  }
  return false;
}

/** Whether the string of `node` lands directly in a shown place. */
export function isShown(node: ts.Node): boolean {
  let at = node;
  for (;;) {
    const parent = at.parent;
    if (
      ts.isParenthesizedExpression(parent) ||
      ts.isTemplateSpan(parent) ||
      ts.isTemplateExpression(parent) ||
      (ts.isConditionalExpression(parent) && parent.condition !== at) ||
      (ts.isBinaryExpression(parent) &&
        (/^(\?\?|\|\||\+)$/.test(parent.operatorToken.getText()) ||
          (parent.operatorToken.getText() === "&&" && parent.right === at)))
    ) {
      at = parent;
      continue;
    }
    if (ts.isJsxExpression(parent)) {
      return ts.isJsxAttribute(parent.parent)
        ? TEXT_NAMES.test(parent.parent.name.getText())
        : true;
    }
    if (ts.isJsxAttribute(parent)) return TEXT_NAMES.test(parent.name.getText());
    if (ts.isPropertyAssignment(parent) || ts.isBindingElement(parent)) {
      // A lone lower-case word is an id, such as a colour's name.
      return (
        parent.initializer === at &&
        TEXT_NAMES.test(parent.name?.getText() ?? "") &&
        !/^[a-z_]+$/.test(literalText(node) ?? "")
      );
    }
    return false;
  }
}

/** The text of a literal, with `{}` for each value put into a template. */
export function literalText(node: ts.Node): string | null {
  if (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) return node.text;
  if (ts.isTemplateExpression(node)) {
    return node.head.text + node.templateSpans.map((span) => `{}${span.literal.text}`).join("");
  }
  return null;
}

/** Whether `node` is text that belongs in the catalogue. */
export function isText(node: ts.Node): boolean {
  if (ts.isJsxText(node)) return hasWord(node.text.replace(/&#?\w+;/g, "")) && !isCode(node);
  const text = literalText(node);
  if (text === null) return false;
  const readable =
    isProse(text) ||
    isPhrase(text) ||
    (ts.isTemplateExpression(node) && hasUnit(text)) ||
    (hasWord(text) && isShown(node));
  return readable && !isCode(node);
}

export interface Found {
  line: number;
  text: string;
}

export function findText(fileName: string, code: string): Found[] {
  const file = ts.createSourceFile(fileName, code, ts.ScriptTarget.Latest, true);
  const found: Found[] = [];
  const visit = (node: ts.Node) => {
    if (isText(node)) {
      found.push({
        line: file.getLineAndCharacterOfPosition(node.getStart()).line + 1,
        text: (ts.isJsxText(node) ? node.text : (literalText(node) ?? "")).trim(),
      });
    }
    ts.forEachChild(node, visit);
  };
  visit(file);
  return found;
}
