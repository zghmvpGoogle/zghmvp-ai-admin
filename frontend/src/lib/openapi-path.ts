/**
 * 纯 TypeScript OpenAPI 路径具体度比较逻辑（供运行时 api-client 与代码生成器共用）。
 */

function splitPathSegments(openApiPath: string): string[] {
  return openApiPath.split('/').filter((segment) => segment.length > 0)
}

function isParamSegment(segment: string): boolean {
  return segment.startsWith('{') && segment.endsWith('}') && segment.length > 2
}

/**
 * 按 OpenAPI 具体度对路径模板排序（返回值 < 0 表示 pathA 更具体，应优先匹配）：
 * 1. 从左到右逐段比较，静态字面量段严格优先于 `{param}` 参数段；
 * 2. 静态段总数更多者优先；
 * 3. 总段数更多者优先；
 * 4. 字典序兜底保证确定性。
 */
export function compareOpenApiPaths(pathA: string, pathB: string): number {
  const segA = splitPathSegments(pathA)
  const segB = splitPathSegments(pathB)
  const sharedLen = Math.min(segA.length, segB.length)

  for (let i = 0; i < sharedLen; i += 1) {
    const aParam = isParamSegment(segA[i] ?? '')
    const bParam = isParamSegment(segB[i] ?? '')
    if (aParam !== bParam) {
      return aParam ? 1 : -1
    }
  }

  const staticCountA = segA.filter((segment) => !isParamSegment(segment)).length
  const staticCountB = segB.filter((segment) => !isParamSegment(segment)).length
  if (staticCountA !== staticCountB) {
    return staticCountB - staticCountA
  }

  if (segA.length !== segB.length) {
    return segB.length - segA.length
  }

  return pathA.localeCompare(pathB)
}
