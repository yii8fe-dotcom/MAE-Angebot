export class ApiError extends Error {
  constructor(message: string, public status: number) { super(message); }
}

export async function api<T>(
  url: string,
  options: RequestInit = {},
): Promise<T> {
  const response = await fetch(url, {
    ...options,
    headers:
      options.body instanceof FormData
        ? options.headers
        : { "Content-Type": "application/json", ...options.headers },
  });
  if (!response.ok) {
    let message = "Die Anfrage konnte nicht ausgeführt werden.";
    try {
      const body = await response.json();
      message =
        typeof body.detail === "string"
          ? body.detail
          : "Bitte alle erforderlichen Angaben und Dateien prüfen.";
    } catch {
      /* readable fallback */
    }
    throw new ApiError(message, response.status);
  }
  return response.json();
}
