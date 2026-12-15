//! Wake pending I/O on both halves of a connection when its pin is revoked.
use std::{
    io,
    pin::Pin,
    task::{Context, Poll},
};

use futures::{AsyncRead, AsyncWrite};
use futures_rustls::TlsStream;
use tokio_util::sync::{CancellationToken, WaitForCancellationFutureOwned};

type Waiter = Pin<Box<WaitForCancellationFutureOwned>>;

pub struct Session<T> {
    tls: TlsStream<T>,
    revoked: bool,
    read: Waiter,
    write: Waiter,
}

impl<T> Session<T> {
    pub(crate) fn new(tls: TlsStream<T>, revoked: CancellationToken) -> Self {
        Self {
            tls,
            read: Box::pin(revoked.clone().cancelled_owned()),
            write: Box::pin(revoked.cancelled_owned()),
            revoked: false,
        }
    }

    pub fn session(&self) -> &rustls::CommonState {
        self.tls.get_ref().1
    }

    fn active(&mut self, cx: &mut Context<'_>, reading: bool) -> io::Result<Pin<&mut TlsStream<T>>>
    where
        T: Unpin,
    {
        let waiter = if reading {
            &mut self.read
        } else {
            &mut self.write
        };
        // Polling the cancellation future checks the token and registers
        // this half's waker. Latch completion for both halves so we never
        // poll a completed future, even on repeated flush or close calls.
        if self.revoked || waiter.as_mut().poll(cx).is_ready() {
            self.revoked = true;
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "peer key revoked",
            ));
        }
        Ok(Pin::new(&mut self.tls))
    }
}

impl<T: AsyncRead + AsyncWrite + Unpin> AsyncRead for Session<T> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        dst: &mut [u8],
    ) -> Poll<io::Result<usize>> {
        self.active(cx, true)?.poll_read(cx, dst)
    }
}

impl<T: AsyncRead + AsyncWrite + Unpin> AsyncWrite for Session<T> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        src: &[u8],
    ) -> Poll<io::Result<usize>> {
        self.active(cx, false)?.poll_write(cx, src)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        self.active(cx, false)?.poll_flush(cx)
    }

    fn poll_close(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        self.active(cx, false)?.poll_close(cx)
    }
}
