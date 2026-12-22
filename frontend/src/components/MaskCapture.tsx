import { Button, InlineNotification } from '@carbon/react'
import { useEffect, useRef, useState } from 'react'

interface Props {
  onCancel: () => void
  onPhoto: (file: File) => void
}

export function MaskCapture({ onCancel, onPhoto }: Props) {
  const video = useRef<HTMLVideoElement>(null)
  const [error, setError] = useState('')
  const [ready, setReady] = useState(false)

  useEffect(() => {
    let closed = false
    const player = video.current!
    let stream: MediaStream | undefined
    function stop() {
      closed = true
      stream?.getTracks().forEach(track => track.stop())
      player.srcObject = null
    }
    function hidden() {
      if (document.hidden) { stop(); onCancel() }
    }
    async function start() {
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: false, video: { facingMode: 'user', width: { ideal: 1280 }, height: { ideal: 720 } },
        })
        if (closed || document.hidden) { stop(); return }
        player.srcObject = stream
        await player.play()
        if (!closed) setReady(true)
      } catch {
        if (!closed) setError('Không mở được camera. Kiểm tra quyền hoặc chọn ảnh có sẵn.')
        stop()
      }
    }
    document.addEventListener('visibilitychange', hidden)
    void start()
    return () => { document.removeEventListener('visibilitychange', hidden); stop() }
  }, [onCancel])

  const capture = () => {
    const player = video.current
    if (!player || !player.videoWidth) return
    const canvas = document.createElement('canvas')
    canvas.width = player.videoWidth
    canvas.height = player.videoHeight
    const context = canvas.getContext('2d')
    if (!context) { setError('Không tạo được ảnh.'); return }
    context.drawImage(player, 0, 0)
    canvas.toBlob(blob => {
      if (!video.current || !player.srcObject) return
      if (!blob) { setError('Không tạo được ảnh.'); return }
      onPhoto(new File([blob], 'khau-trang.jpg', { type: 'image/jpeg' }))
    }, 'image/jpeg', 0.92)
  }

  return <div className="mask-camera">
    <video ref={video} muted playsInline aria-label="Xem trước ảnh đeo khẩu trang" />
    {error && <InlineNotification kind="error" title={error} hideCloseButton />}
    <Button type="button" size="sm" disabled={!ready} onClick={capture}>Chụp ảnh khẩu trang</Button>
    <Button type="button" size="sm" kind="ghost" onClick={onCancel}>Hủy chụp</Button>
  </div>
}
