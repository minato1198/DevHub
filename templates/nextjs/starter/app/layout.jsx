import './globals.css'

export const metadata = {
  title: 'DevHub Next.js',
  description: 'DevHub starter workspace',
}

export default function RootLayout({ children }) {
  return (
    <html lang="ja">
      <body>{children}</body>
    </html>
  )
}
