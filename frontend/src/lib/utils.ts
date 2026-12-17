import { type ClassValue, clsx } from "clsx"
import { twMerge } from "tailwind-merge"

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs))
}

/**
 * http(s) URL이면 정규화된 URL을, 그 외(javascript: 등)는 undefined를 반환한다.
 * 사용자가 입력한 URL을 링크(href)로 쓸 때 스크립트 실행을 막기 위해 사용한다.
 */
export function toSafeHttpUrl(value: string): string | undefined {
  try {
    const url = new URL(value)
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : undefined
  } catch {
    return undefined
  }
}
