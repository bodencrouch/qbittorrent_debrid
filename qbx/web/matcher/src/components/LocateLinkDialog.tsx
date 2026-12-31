import { useEffect, useState } from "react"
import { ControlApi, type LinkCandidate, type TorrentInfo } from "@/api/backend"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Spinner } from "@/components/ui/spinner"
import { formatSize, getErrorMessage } from "@/lib/utils"
import { toast } from "@/lib/toast"

interface LocateLinkDialogProps {
  torrent: TorrentInfo | null
  onClose: () => void
  onLinked?: () => void
}

export function LocateLinkDialog({ torrent, onClose, onLinked }: LocateLinkDialogProps) {
  const [loading, setLoading] = useState(false)
  const [candidates, setCandidates] = useState<LinkCandidate[]>([])
  const [applying, setApplying] = useState<string | null>(null)
  const [linked, setLinked] = useState<Set<string>>(new Set())

  useEffect(() => {
    if (!torrent) return
    let cancelled = false
    setLoading(true)
    setCandidates([])
    setLinked(new Set())
    ControlApi.locateLinks(torrent.hash)
      .then((res) => {
        if (!cancelled) setCandidates(res.candidates || [])
      })
      .catch((err) => {
        if (!cancelled) toast.error(getErrorMessage(err))
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [torrent])

  if (!torrent) return null

  const candidateKey = (c: LinkCandidate) => `${c.file_index}:${c.on_disk_path}`

  const apply = async (c: LinkCandidate) => {
    const key = candidateKey(c)
    setApplying(key)
    try {
      const out = await ControlApi.applyLink(torrent.hash, c.file_index, c.on_disk_path)
      if (out.ok) {
        toast.success("File linked. Recheck confirmed it.")
        setLinked((prev) => new Set(prev).add(key))
        onLinked?.()
      } else if (out.reason === "recheck_unconfirmed") {
        toast.error("Recheck did not confirm the file. Torrent stays stopped.")
      } else {
        toast.error(`Link skipped: ${out.reason}`)
      }
    } catch (err) {
      toast.error(getErrorMessage(err))
    } finally {
      setApplying(null)
    }
  }

  return (
    <Dialog open={!!torrent} onOpenChange={(open) => { if (!open) onClose() }}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>Find file on disk</DialogTitle>
          <DialogDescription>
            Copies that match this torrent's missing files by size. Linking stops the
            torrent, hardlinks the copy, and rechecks before it starts again.
          </DialogDescription>
        </DialogHeader>
        <div className="text-xs text-muted-foreground truncate">{torrent.name}</div>
        {loading ? (
          <div className="flex items-center gap-2 py-6 justify-center text-sm text-muted-foreground">
            <Spinner className="size-4" /> Scanning…
          </div>
        ) : candidates.length === 0 ? (
          <div className="py-6 text-center text-sm text-muted-foreground">
            No matching copies found.
          </div>
        ) : (
          <div className="max-h-[50vh] overflow-y-auto space-y-2">
            {candidates.map((c) => {
              const key = candidateKey(c)
              const isLinked = linked.has(key)
              return (
                <div
                  key={key}
                  className="flex items-center gap-3 rounded-md border border-border/60 px-3 py-2 text-xs"
                >
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <div className="truncate font-medium" title={c.torrent_file.name}>
                      {c.torrent_file.name}
                    </div>
                    <div className="truncate text-muted-foreground" title={c.on_disk_path}>
                      {c.on_disk_path}
                    </div>
                    <div className="flex items-center gap-2 text-muted-foreground">
                      <span>{formatSize(c.size)}</span>
                      <Badge variant="outline" className="text-[10px]">
                        {c.source === "torrent" ? "other torrent" : "disk"}
                      </Badge>
                      {c.digest_confirmed && (
                        <Badge variant="outline" className="text-[10px]">hashed</Badge>
                      )}
                    </div>
                  </div>
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={!!applying || isLinked}
                    onClick={() => void apply(c)}
                  >
                    {isLinked ? "Linked" : applying === key ? "Linking…" : "Link file"}
                  </Button>
                </div>
              )
            })}
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}
